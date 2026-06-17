#!/usr/bin/env python3
"""Retrieve teletext pages from the Yle Delta endpoint."""

from __future__ import annotations

import argparse
import base64
import configparser
import hashlib
import re
import sys
import time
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
EDIT_TF_PAYLOAD_LENGTH = 1167
EDIT_TF_24_ROW_PAYLOAD_LENGTH = 1120
EDIT_TF_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
EDIT_TF_DEFAULT_BASE_URL = "https://edit.tf/"
EDIT_TF_DEFAULT_CHARSET = 2
UPLOAD_ROW_0 = b"FM411S02" + b" " * 32
UPLOAD_ROW_1 = b" " * 33 + b"26JUL01"


class YleTtvError(Exception):
    """Application-level error suitable for CLI display."""


@dataclass(frozen=True)
class DeltaConfig:
    endpoint: str
    userid: str
    service: str
    key1: str
    key2: str


@dataclass(frozen=True)
class PublishConfig:
    username: str
    targets: tuple[str, ...]
    display_seconds: int


@dataclass(frozen=True)
class EditTfConfig:
    base_url: str
    charset: int


@dataclass(frozen=True)
class EditTfPage:
    charset: int
    rows: list[bytes]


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


def read_edit_tf_config(path: Path) -> EditTfConfig:
    parser = configparser.ConfigParser()
    loaded = parser.read(path)
    if not loaded:
        raise YleTtvError(f"Could not read config file: {path}")
    base_url = parser.get("edit_tf", "base_url", fallback=EDIT_TF_DEFAULT_BASE_URL).strip()
    if not base_url:
        raise YleTtvError("edit_tf base_url must not be empty")
    charset = parse_edit_tf_charset(
        parser.get("edit_tf", "charset", fallback=str(EDIT_TF_DEFAULT_CHARSET))
    )
    return EditTfConfig(base_url=base_url, charset=charset)


def parse_edit_tf_charset(value: str) -> int:
    text = value.strip().lower()
    if text.startswith("0x"):
        text = text[2:]
    if not re.fullmatch(r"[0-9a-f]", text):
        raise YleTtvError("edit_tf charset must be a single hex nybble")
    return int(text, 16)


def read_publish_config(path: Path) -> PublishConfig:
    parser = configparser.ConfigParser()
    loaded = parser.read(path)
    if not loaded:
        raise YleTtvError(f"Could not read config file: {path}")
    if "publish" not in parser:
        raise YleTtvError("Config file must contain a [publish] section for put")

    section = parser["publish"]
    username = section.get("username", "").strip()
    if not username:
        raise YleTtvError("Missing required publish config value: username")

    targets = tuple(
        target.strip()
        for target in section.get("targets", "").split(",")
        if target.strip()
    )
    if not targets:
        raise YleTtvError("Missing required publish config value: targets")
    bad_targets = [
        target
        for target in targets
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", target)
    ]
    if bad_targets:
        raise YleTtvError(f"Invalid publish target names: {', '.join(bad_targets)}")

    display_seconds_text = section.get("display_seconds", "15").strip()
    try:
        display_seconds = int(display_seconds_text)
    except ValueError as exc:
        raise YleTtvError("publish display_seconds must be an integer") from exc
    if display_seconds <= 0:
        raise YleTtvError("publish display_seconds must be greater than zero")

    return PublishConfig(
        username=username,
        targets=targets,
        display_seconds=display_seconds,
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


def build_inner_publish_request(
    service: str,
    page_number: str,
    publish: PublishConfig,
    ep1_data: bytes,
    timestamp_ms: int | None = None,
) -> bytes:
    if timestamp_ms is None:
        timestamp_ms = int(time.time() * 1000)

    root = ET.Element("delta-request", {"service": service})
    create_publish = ET.SubElement(root, "create_publish")
    ET.SubElement(create_publish, "subject").text = "TTVEditor"
    content = ET.SubElement(create_publish, "content")
    ttv = ET.SubElement(content, "ttv")
    ET.SubElement(ttv, "subpages", {"time": str(timestamp_ms)})
    ET.SubElement(ttv, "ttv_direct_use").text = "true"
    target = ET.SubElement(ttv, "target")
    for target_name in publish.targets:
        ET.SubElement(target, target_name).text = "yes"
    ET.SubElement(ttv, "command").text = "julkaise"
    ET.SubElement(ttv, "pagenumber").text = page_number
    ET.SubElement(ttv, "username").text = publish.username
    ET.SubElement(ttv, "time").text = str(publish.display_seconds)
    singlepage = ET.SubElement(ttv, "singlepage")
    ET.SubElement(singlepage, "s01", {"encoder": "url"}).text = encode_upload_page(
        ep1_data
    )

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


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

    if root.tag == "syntax_error":
        code = root.findtext("code")
        if code == "1":
            raise YleTtvError("Invalid credentials")
        raise YleTtvError(f"Server returned syntax error code {code}")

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
    if singlepage is not None and len(singlepage) == 0:
        page_number = root.findtext(".//ttv/pagenumber")
        if page_number:
            raise YleTtvError(f"Page {page_number} was not found")
        raise YleTtvError("Page was not found")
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

    # The HTTP payload starts with an extra spacer row that is not part of the
    # .ep1 body. Preserve the received page rows byte-for-byte after that.
    ep1_rows = [*rows[1:], b" " * ROW_WIDTH]
    if len(ep1_rows) != ROW_COUNT:
        raise YleTtvError(f"Internal row conversion error: got {len(ep1_rows)} rows")
    return EP1_PREFIX + b"".join(ep1_rows) + EP1_SUFFIX


def ep1_to_rows(ep1_data: bytes) -> list[bytes]:
    if len(ep1_data) != len(EP1_PREFIX) + ROW_COUNT * ROW_WIDTH + len(EP1_SUFFIX):
        raise YleTtvError("Input .ep1 file must be exactly 1008 bytes")
    if not ep1_data.startswith(EP1_PREFIX):
        raise YleTtvError("Input .ep1 file has an unexpected prefix")
    if not ep1_data.endswith(EP1_SUFFIX):
        raise YleTtvError("Input .ep1 file has an unexpected suffix")

    body = ep1_data[len(EP1_PREFIX) : -len(EP1_SUFFIX)]
    return [body[index : index + ROW_WIDTH] for index in range(0, len(body), ROW_WIDTH)]


def ep1_to_upload_rows(ep1_data: bytes) -> list[bytes]:
    ep1_rows = ep1_to_rows(ep1_data)
    return [UPLOAD_ROW_0, UPLOAD_ROW_1, *ep1_rows[1:24]]


def encode_upload_page(ep1_data: bytes) -> str:
    page_bytes = b"\r\n".join(ep1_to_upload_rows(ep1_data)) + b"\r\n"
    return urllib.parse.quote_plus(page_bytes)


def edit_tf_fragment_from_rows(rows: list[bytes], charset: int) -> str:
    if charset < 0 or charset > 15:
        raise YleTtvError("edit.tf charset must be between 0 and 15")
    if len(rows) != ROW_COUNT:
        raise YleTtvError(f"Expected {ROW_COUNT} rows, got {len(rows)}")
    bad_rows = [index for index, row in enumerate(rows) if len(row) != ROW_WIDTH]
    if bad_rows:
        raise YleTtvError(f"Rows are not {ROW_WIDTH} bytes wide: {bad_rows}")

    cells = [byte & 0x7F for row in rows for byte in row]
    chars = []
    bit_index = 0
    total_bits = ROW_COUNT * ROW_WIDTH * 7
    for _ in range(EDIT_TF_PAYLOAD_LENGTH):
        value = 0
        for _ in range(6):
            value <<= 1
            if bit_index < total_bits:
                cell = cells[bit_index // 7]
                shift = 6 - (bit_index % 7)
                value |= (cell >> shift) & 1
            bit_index += 1
        chars.append(EDIT_TF_ALPHABET[value])
    return f"{charset:x}:" + "".join(chars)


def edit_tf_url_from_ep1(ep1_data: bytes, base_url: str, charset: int) -> str:
    return _base_url_with_hash(base_url) + edit_tf_fragment_from_rows(
        ep1_to_rows(ep1_data), charset
    )


def ep1_from_edit_tf_url(url_or_fragment: str) -> bytes:
    page = edit_tf_page_from_url(url_or_fragment)
    # edit.tf charset is display metadata. The known Yle upload XML has no
    # separate charset field, so upload uses only the decoded teletext bytes.
    return EP1_PREFIX + b"".join(page.rows) + EP1_SUFFIX


def edit_tf_rows_from_url(url_or_fragment: str) -> list[bytes]:
    return edit_tf_page_from_url(url_or_fragment).rows


def edit_tf_page_from_url(url_or_fragment: str) -> EditTfPage:
    fragment = _edit_tf_fragment(url_or_fragment)
    match = re.fullmatch(r"[0-9a-fA-F]:(.*)", fragment)
    if not match:
        raise YleTtvError("edit.tf URL fragment must have the form N:PAYLOAD")
    charset = int(fragment[0], 16)
    payload = match.group(1)
    if len(payload) == EDIT_TF_24_ROW_PAYLOAD_LENGTH:
        raise YleTtvError("24-row edit.tf URLs are not supported")
    if len(payload) != EDIT_TF_PAYLOAD_LENGTH:
        raise YleTtvError(
            f"edit.tf payload must be {EDIT_TF_PAYLOAD_LENGTH} characters"
        )

    bits = []
    for index, char in enumerate(payload):
        value = EDIT_TF_ALPHABET.find(char)
        if value == -1:
            raise YleTtvError(
                f"edit.tf payload contains invalid character at position {index}"
            )
        for shift in range(5, -1, -1):
            bits.append((value >> shift) & 1)

    cells = []
    for cell_index in range(ROW_COUNT * ROW_WIDTH):
        value = 0
        for bit_offset in range(7):
            value = (value << 1) | bits[cell_index * 7 + bit_offset]
        cells.append(value)

    rows = []
    for row_index in range(ROW_COUNT):
        start = row_index * ROW_WIDTH
        rows.append(bytes(cells[start : start + ROW_WIDTH]))
    return EditTfPage(charset=charset, rows=rows)


def _edit_tf_fragment(url_or_fragment: str) -> str:
    value = url_or_fragment.strip()
    if "#" in value:
        value = value.split("#", 1)[1]
    return value


def _base_url_with_hash(base_url: str) -> str:
    if "#" in base_url:
        return base_url.split("#", 1)[0] + "#"
    return base_url + ("#" if base_url.endswith("/") else "/#")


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


def download_page_as_edit_tf_url(
    config: DeltaConfig,
    edit_tf: EditTfConfig,
    page: int,
    subpage: int,
    timeout: float,
) -> str:
    ep1_data = download_page(config, page, subpage, timeout)
    return edit_tf_url_from_ep1(ep1_data, edit_tf.base_url, edit_tf.charset)


def parse_publish_response(response_xml: bytes, config: DeltaConfig) -> str:
    inner_xml = parse_delta_envelope(response_xml, config)
    try:
        root = ET.fromstring(inner_xml)
    except ET.ParseError as exc:
        raise YleTtvError(f"Invalid inner response XML: {exc}") from exc

    error = root.find(".//create_publish/error")
    if error is not None and error.text:
        raise YleTtvError(f"Upload failed: server returned error code {error.text}")

    reference = root.find(".//create_publish/reference")
    if reference is None or not reference.text:
        raise YleTtvError("Upload response did not contain a create_publish reference")
    return reference.text


def upload_page(
    config: DeltaConfig,
    publish: PublishConfig,
    page: int,
    subpage: int,
    ep1_data: bytes,
    timeout: float,
) -> str:
    page_number = format_page_number(page, subpage)
    inner_request = build_inner_publish_request(
        config.service,
        page_number,
        publish,
        ep1_data,
    )
    request_envelope = build_delta_envelope(
        config.userid, config.key1, config.key2, inner_request
    )
    response = post_envelope(config.endpoint, request_envelope, timeout)
    return parse_publish_response(response, config)


def upload_page_from_edit_tf_url(
    config: DeltaConfig,
    publish: PublishConfig,
    page: int,
    subpage: int,
    url: str,
    timeout: float,
) -> str:
    ep1_data = ep1_from_edit_tf_url(url)
    return upload_page(config, publish, page, subpage, ep1_data, timeout)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Get and put Yle teletext pages in .ep1 format.",
    )
    parser.add_argument("--config", required=True, type=Path, help="INI config path")
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="HTTPS request timeout in seconds",
    )
    parser.add_argument("--version", action="version", version=USER_AGENT)
    subparsers = parser.add_subparsers(dest="command", required=True)

    get_parser = subparsers.add_parser("get", help="Download a teletext page")
    get_parser.add_argument("--page", required=True, type=int, help="Teletext page number")
    get_parser.add_argument(
        "--subpage", required=True, type=int, help="Teletext subpage number"
    )
    get_parser.add_argument("--file", required=True, type=Path, help="Output .ep1 path")

    get_etf_parser = subparsers.add_parser(
        "get-etf", help="Download a teletext page as an edit.tf URL"
    )
    get_etf_parser.add_argument(
        "--page", required=True, type=int, help="Teletext page number"
    )
    get_etf_parser.add_argument(
        "--subpage", required=True, type=int, help="Teletext subpage number"
    )

    put_parser = subparsers.add_parser("put", help="Upload a teletext page")
    put_parser.add_argument("--page", required=True, type=int, help="Teletext page number")
    put_parser.add_argument(
        "--subpage", required=True, type=int, help="Teletext subpage number"
    )
    put_parser.add_argument("--file", required=True, type=Path, help="Input .ep1 path")

    put_etf_parser = subparsers.add_parser(
        "put-etf", help="Upload a teletext page from an edit.tf URL"
    )
    put_etf_parser.add_argument(
        "--page", required=True, type=int, help="Teletext page number"
    )
    put_etf_parser.add_argument(
        "--subpage", required=True, type=int, help="Teletext subpage number"
    )
    put_etf_parser.add_argument("--url", required=True, help="edit.tf URL or fragment")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        config = read_config(args.config)
        if args.command == "get":
            page = download_page(config, args.page, args.subpage, args.timeout)
            args.file.write_bytes(page)
        elif args.command == "get-etf":
            edit_tf = read_edit_tf_config(args.config)
            print(
                download_page_as_edit_tf_url(
                    config, edit_tf, args.page, args.subpage, args.timeout
                )
            )
        elif args.command == "put":
            publish = read_publish_config(args.config)
            reference = upload_page(
                config,
                publish,
                args.page,
                args.subpage,
                args.file.read_bytes(),
                args.timeout,
            )
            print(reference)
        elif args.command == "put-etf":
            publish = read_publish_config(args.config)
            reference = upload_page_from_edit_tf_url(
                config,
                publish,
                args.page,
                args.subpage,
                args.url,
                args.timeout,
            )
            print(reference)
        else:
            raise YleTtvError(f"Unknown command: {args.command}")
    except YleTtvError as exc:
        parser.exit(1, f"{APP_NAME}: {exc}\n")
    except OSError as exc:
        parser.exit(1, f"{APP_NAME}: {exc}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
