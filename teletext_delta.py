#!/usr/bin/env python3
"""Retrieve teletext pages from the Yle Delta endpoint."""

from __future__ import annotations

import argparse
import base64
import configparser
import hashlib
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path


APP_NAME = "ylettv-cli"
APP_VERSION = "0.1"
USER_AGENT = f"{APP_NAME}/{APP_VERSION}"

EP1_PREFIX = bytes([0xFE, 0x01, 0x18, 0x00, 0x00, 0x00])
EP1_SUFFIX = bytes([0x00, 0x00])
ROW_WIDTH = 40
ROW_COUNT = 25


class YleTtvError(Exception):
    """Application-level error suitable for CLI display."""


@dataclass(frozen=True)
class DeltaConfig:
    endpoint: str
    userid: str
    service: str
    key1: str
    key2: str


def read_config(path: Path) -> DeltaConfig:
    parser = configparser.ConfigParser()
    loaded = parser.read(path)
    if not loaded:
        raise YleTtvError(f"Could not read config file: {path}")
    if "delta" not in parser:
        raise YleTtvError("Config file must contain a [delta] section")

    section = parser["delta"]
    required = ("endpoint", "userid", "service", "key1", "key2")
    missing = [name for name in required if not section.get(name)]
    if missing:
        raise YleTtvError(f"Missing required config values: {', '.join(missing)}")

    return DeltaConfig(
        endpoint=section["endpoint"],
        userid=section["userid"],
        service=section["service"],
        key1=section["key1"],
        key2=section["key2"],
    )


def format_page_number(page: int, subpage: int) -> str:
    if page < 100 or page > 999:
        raise YleTtvError("--page must be a three-digit teletext page number")
    if subpage < 0 or subpage > 99:
        raise YleTtvError("--subpage must be between 0 and 99")
    return f"{page}-{subpage:02d}"


def md5_for_payload(key1: str, payload: str, key2: str) -> str:
    data = key1.encode("utf-8") + payload.encode("ascii") + key2.encode("utf-8")
    return hashlib.md5(data).hexdigest()


def build_inner_request(service: str, page_number: str) -> bytes:
    root = ET.Element("delta-request", {"service": service})
    command = ET.SubElement(root, "command")
    request = ET.SubElement(command, "request")
    ttv = ET.SubElement(request, "ttv")
    ET.SubElement(ttv, "command").text = "hae-ttv"
    ET.SubElement(ttv, "pagenumber").text = page_number

    body = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return body


def build_delta_envelope(userid: str, key1: str, key2: str, inner_xml: bytes) -> bytes:
    payload = base64.b64encode(inner_xml).decode("ascii")
    digest = md5_for_payload(key1, payload, key2)
    envelope = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<delta-envelope userid="{_escape_xml_attr(userid)}" md5="{digest}">'
        f"{payload}</delta-envelope>"
    )
    return envelope.encode("utf-8")


def _escape_xml_attr(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def post_envelope(endpoint: str, envelope: bytes, timeout: float) -> bytes:
    request = urllib.request.Request(
        endpoint,
        data=envelope,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except OSError as exc:
        raise YleTtvError(f"HTTP request failed: {exc}") from exc


def extract_http_body(data: bytes) -> bytes:
    marker = b"\r\n\r\n"
    if marker in data and data.startswith(b"HTTP/"):
        return data.split(marker, 1)[1]
    marker = b"\n\n"
    if marker in data and data.startswith(b"HTTP/"):
        return data.split(marker, 1)[1]
    return data


def parse_delta_envelope(envelope_xml: bytes, config: DeltaConfig) -> bytes:
    body = extract_http_body(envelope_xml)
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise YleTtvError(f"Invalid delta envelope XML: {exc}") from exc

    if root.tag != "delta-envelope":
        raise YleTtvError(f"Unexpected response root element: {root.tag}")

    payload = (root.text or "").strip()
    expected_md5 = root.attrib.get("md5")
    actual_md5 = md5_for_payload(config.key1, payload, config.key2)
    if expected_md5 != actual_md5:
        raise YleTtvError(
            f"Response MD5 mismatch: expected {expected_md5}, calculated {actual_md5}"
        )

    try:
        return base64.b64decode(payload, validate=True)
    except ValueError as exc:
        raise YleTtvError("Response payload is not valid base64") from exc


def extract_page_rows(inner_response_xml: bytes) -> list[bytes]:
    try:
        root = ET.fromstring(inner_response_xml)
    except ET.ParseError as exc:
        raise YleTtvError(f"Invalid inner response XML: {exc}") from exc

    singlepage = root.find(".//singlepage")
    if singlepage is None or len(singlepage) != 1:
        raise YleTtvError("Response does not contain exactly one singlepage payload")

    page_node = singlepage[0]
    if page_node.attrib.get("encoder") != "url":
        raise YleTtvError("Unsupported page encoder; expected encoder=\"url\"")

    encoding = page_node.attrib.get("encoding", "ISO-8859-1")
    if encoding.upper() not in {"ISO-8859-1", "ISO8859-1"}:
        raise YleTtvError(f"Unsupported page encoding: {encoding}")

    raw_text = page_node.text or ""
    decoded_text = urllib.parse.unquote_plus(raw_text, encoding="latin-1")
    decoded = decoded_text.encode("latin-1")
    rows = decoded.split(b"\r\n")
    if rows and rows[-1] == b"":
        rows = rows[:-1]

    if len(rows) != ROW_COUNT:
        raise YleTtvError(f"Expected {ROW_COUNT} rows, got {len(rows)}")
    bad_rows = [index for index, row in enumerate(rows) if len(row) != ROW_WIDTH]
    if bad_rows:
        raise YleTtvError(f"Rows are not {ROW_WIDTH} bytes wide: {bad_rows}")
    return rows


def rows_to_ep1(rows: list[bytes]) -> bytes:
    if len(rows) != ROW_COUNT:
        raise YleTtvError(f"Expected {ROW_COUNT} rows, got {len(rows)}")
    bad_rows = [index for index, row in enumerate(rows) if len(row) != ROW_WIDTH]
    if bad_rows:
        raise YleTtvError(f"Rows are not {ROW_WIDTH} bytes wide: {bad_rows}")

    # The HTTP payload starts with a spacer row. The .ep1 format stores the
    # date row first; this downloader intentionally blanks that ignored row.
    ep1_rows = [b" " * ROW_WIDTH, *rows[2:], b" " * ROW_WIDTH]
    if len(ep1_rows) != ROW_COUNT:
        raise YleTtvError(f"Internal row conversion error: got {len(ep1_rows)} rows")
    return EP1_PREFIX + b"".join(ep1_rows) + EP1_SUFFIX


def response_to_ep1(response_xml: bytes, config: DeltaConfig) -> bytes:
    inner_xml = parse_delta_envelope(response_xml, config)
    rows = extract_page_rows(inner_xml)
    return rows_to_ep1(rows)


def download_page(config: DeltaConfig, page: int, subpage: int, timeout: float) -> bytes:
    page_number = format_page_number(page, subpage)
    inner_request = build_inner_request(config.service, page_number)
    request_envelope = build_delta_envelope(
        config.userid, config.key1, config.key2, inner_request
    )
    response = post_envelope(config.endpoint, request_envelope, timeout)
    return response_to_ep1(response, config)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Download a Yle teletext page into .ep1 format.",
    )
    parser.add_argument("--config", required=True, type=Path, help="INI config path")
    parser.add_argument("--page", required=True, type=int, help="Teletext page number")
    parser.add_argument(
        "--subpage", required=True, type=int, help="Teletext subpage number"
    )
    parser.add_argument("--output", required=True, type=Path, help="Output .ep1 path")
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="HTTPS request timeout in seconds",
    )
    parser.add_argument("--version", action="version", version=USER_AGENT)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        config = read_config(args.config)
        page = download_page(config, args.page, args.subpage, args.timeout)
        args.output.write_bytes(page)
    except YleTtvError as exc:
        parser.exit(1, f"{APP_NAME}: {exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
