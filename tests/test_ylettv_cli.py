import base64
import re
import unittest
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import teletext_delta


ROOT = Path(__file__).resolve().parents[1]
INVALID_CREDENTIALS_CAPTURE = ROOT / "example_data" / "invalid-credentials.txt"
REQUEST_CAPTURE = ROOT / "example_data" / "read" / "01-http-request.txt"
RESPONSE_CAPTURE = ROOT / "example_data" / "read" / "02-http-response.txt"
SUBPAGE_NOT_FOUND_CAPTURE = ROOT / "example_data" / "read" / "subpage-not-found.txt"
WRITE_REQUEST_CAPTURE = ROOT / "example_data" / "write" / "01-http-request.txt"
WRITE_RESPONSE_CAPTURE = ROOT / "example_data" / "write" / "02-http-response.txt"
PERMISSION_DENIED_CAPTURE = ROOT / "example_data" / "write" / "permission-denied.txt"
SAMPLE_EP1 = ROOT / "example_data" / "page.ep1"

SAMPLE_CONFIG = teletext_delta.DeltaConfig(
    endpoint="https://example.invalid/path/to/delta.php",
    userid="your-user-id",
    service="your-service-name",
    key1="your-key1",
    key2="your-key2",
)
SAMPLE_PUBLISH = teletext_delta.PublishConfig(
    username="your-publish-username",
    targets=("tv1", "tv2", "web"),
    display_seconds=15,
)


def envelope_parts(path: Path) -> tuple[str, str]:
    data = path.read_text(encoding="latin-1")
    match = re.search(
        r'<delta-envelope[^>]* md5="([^"]+)"[^>]*>(.*?)</delta-envelope>',
        data,
        re.S,
    )
    if match is None:
        raise AssertionError(f"Could not find delta envelope in {path}")
    return match.group(1), match.group(2)


class YleTtvCliTest(unittest.TestCase):
    def test_sample_request_md5_matches_capture(self):
        expected, payload = envelope_parts(REQUEST_CAPTURE)

        digest = teletext_delta.md5_for_payload(
            SAMPLE_CONFIG.key1, payload, SAMPLE_CONFIG.key2
        )

        self.assertEqual("6dab90905277f9c568f2475bbe714e88", expected)
        self.assertEqual(expected, digest)

    def test_sample_response_md5_matches_capture(self):
        expected, payload = envelope_parts(RESPONSE_CAPTURE)

        digest = teletext_delta.md5_for_payload(
            SAMPLE_CONFIG.key1, payload, SAMPLE_CONFIG.key2
        )

        self.assertEqual("3ae6a826f036a095a15e32851e217dc2", expected)
        self.assertEqual(expected, digest)

    def test_parse_delta_envelope_reports_invalid_credentials(self):
        with self.assertRaisesRegex(teletext_delta.YleTtvError, "Invalid credentials"):
            teletext_delta.parse_delta_envelope(
                INVALID_CREDENTIALS_CAPTURE.read_bytes(),
                SAMPLE_CONFIG,
            )

    def test_sample_write_request_md5_matches_capture(self):
        expected, payload = envelope_parts(WRITE_REQUEST_CAPTURE)

        digest = teletext_delta.md5_for_payload(
            SAMPLE_CONFIG.key1, payload, SAMPLE_CONFIG.key2
        )

        self.assertEqual("882a2808d87cce1dc2d87eb10da1adf7", expected)
        self.assertEqual(expected, digest)

    def test_sample_write_response_md5_matches_capture(self):
        expected, payload = envelope_parts(WRITE_RESPONSE_CAPTURE)

        digest = teletext_delta.md5_for_payload(
            SAMPLE_CONFIG.key1, payload, SAMPLE_CONFIG.key2
        )

        self.assertEqual("7dcb078fba1ffbdae1ecf62a0434d5a2", expected)
        self.assertEqual(expected, digest)

    def test_decode_response_rows(self):
        response = RESPONSE_CAPTURE.read_bytes()

        inner_xml = teletext_delta.parse_delta_envelope(response, SAMPLE_CONFIG)
        rows = teletext_delta.extract_page_rows(inner_xml)

        self.assertEqual(teletext_delta.ROW_COUNT, len(rows))
        self.assertTrue(all(len(row) == teletext_delta.ROW_WIDTH for row in rows))
        self.assertEqual(b" " * 40, rows[0])
        self.assertIn(b"(ttvsys)", rows[1])
        self.assertEqual(b"\x07                                   3/11", rows[2])

    def test_extract_page_rows_reports_missing_page(self):
        inner_response = base64.b64decode(
            SUBPAGE_NOT_FOUND_CAPTURE.read_text(encoding="latin-1").strip()
        )

        with self.assertRaisesRegex(
            teletext_delta.YleTtvError,
            "Page 555-10 was not found",
        ):
            teletext_delta.extract_page_rows(inner_response)

    def test_response_to_ep1_preserves_received_date_row(self):
        response = RESPONSE_CAPTURE.read_bytes()
        inner_xml = teletext_delta.parse_delta_envelope(response, SAMPLE_CONFIG)
        rows = teletext_delta.extract_page_rows(inner_xml)
        sample = bytearray(SAMPLE_EP1.read_bytes())
        sample[6 : 6 + teletext_delta.ROW_WIDTH] = rows[1]

        generated = teletext_delta.response_to_ep1(response, SAMPLE_CONFIG)
        generated_first_row = generated[6 : 6 + teletext_delta.ROW_WIDTH]

        self.assertEqual(1008, len(generated))
        self.assertEqual(rows[1], generated_first_row)
        self.assertEqual(bytes(sample), generated)

    def test_build_request_contains_page_number_and_valid_md5(self):
        inner_request = teletext_delta.build_inner_request(
            SAMPLE_CONFIG.service, teletext_delta.format_page_number(590, 3)
        )
        envelope = teletext_delta.build_delta_envelope(
            SAMPLE_CONFIG.userid,
            SAMPLE_CONFIG.key1,
            SAMPLE_CONFIG.key2,
            inner_request,
        )
        digest, payload = envelope_parts_from_bytes(envelope)

        decoded = base64.b64decode(payload).decode("utf-8")
        calculated = teletext_delta.md5_for_payload(
            SAMPLE_CONFIG.key1, payload, SAMPLE_CONFIG.key2
        )

        self.assertEqual(digest, calculated)
        self.assertIn("<pagenumber>590-03</pagenumber>", decoded)

    def test_ep1_to_upload_rows_matches_write_fixture_payload(self):
        ep1_data = SAMPLE_EP1.read_bytes()
        fixture_inner = decode_envelope_payload(WRITE_REQUEST_CAPTURE)
        root = ET.fromstring(fixture_inner)
        raw_page = root.find(".//singlepage/*").text
        fixture_rows = urllib.parse.unquote_plus(
            raw_page, encoding="latin-1"
        ).encode("latin-1").split(b"\r\n")[:-1]

        generated_rows = teletext_delta.ep1_to_upload_rows(ep1_data)

        self.assertEqual(fixture_rows, generated_rows)

    def test_build_publish_request_contains_expected_fields(self):
        inner_request = teletext_delta.build_inner_publish_request(
            SAMPLE_CONFIG.service,
            teletext_delta.format_page_number(590, 3),
            SAMPLE_PUBLISH,
            SAMPLE_EP1.read_bytes(),
            timestamp_ms=1780777531344,
        )
        root = ET.fromstring(inner_request)

        self.assertEqual("your-service-name", root.attrib["service"])
        self.assertEqual("julkaise", root.findtext(".//ttv/command"))
        self.assertEqual("590-03", root.findtext(".//ttv/pagenumber"))
        self.assertEqual("your-publish-username", root.findtext(".//ttv/username"))
        self.assertEqual("15", root.findtext(".//ttv/time"))
        self.assertEqual("yes", root.findtext(".//target/tv1"))
        self.assertEqual("yes", root.findtext(".//target/tv2"))
        self.assertEqual("yes", root.findtext(".//target/web"))
        self.assertEqual("1780777531344", root.find(".//subpages").attrib["time"])

    def test_parse_publish_response_extracts_reference(self):
        reference = teletext_delta.parse_publish_response(
            WRITE_RESPONSE_CAPTURE.read_bytes(),
            SAMPLE_CONFIG,
        )

        self.assertEqual("1769073422112", reference)

    def test_parse_publish_response_reports_server_error_code(self):
        inner_response = base64.b64decode(
            PERMISSION_DENIED_CAPTURE.read_text(encoding="latin-1").strip()
        )

        with self.assertRaisesRegex(
            teletext_delta.YleTtvError,
            "Upload failed: server returned error code 200",
        ):
            parse_inner_publish_response(inner_response)

    def test_cli_parser_uses_global_config_and_command_file(self):
        parser = teletext_delta.build_arg_parser()

        get_args = parser.parse_args(
            [
                "--config",
                "config.ini",
                "get",
                "--page",
                "590",
                "--subpage",
                "3",
                "--file",
                "page.ep1",
            ]
        )
        put_args = parser.parse_args(
            [
                "--config",
                "config.ini",
                "put",
                "--page",
                "590",
                "--subpage",
                "3",
                "--file",
                "page.ep1",
            ]
        )

        self.assertEqual("get", get_args.command)
        self.assertEqual("put", put_args.command)
        self.assertEqual(Path("config.ini"), get_args.config)
        self.assertEqual(Path("page.ep1"), put_args.file)

    def test_post_uses_app_user_agent(self):
        with mock.patch.object(urllib.request, "urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = b"ok"

            result = teletext_delta.post_envelope(SAMPLE_CONFIG.endpoint, b"<x/>", 12.5)

        request = urlopen.call_args.args[0]
        self.assertEqual(b"ok", result)
        self.assertEqual(teletext_delta.USER_AGENT, request.get_header("User-agent"))
        self.assertEqual(
            "application/x-www-form-urlencoded",
            request.get_header("Content-type"),
        )


def envelope_parts_from_bytes(data: bytes) -> tuple[str, str]:
    text = data.decode("utf-8")
    match = re.search(
        r'<delta-envelope[^>]* md5="([^"]+)"[^>]*>(.*?)</delta-envelope>',
        text,
        re.S,
    )
    if match is None:
        raise AssertionError("Could not find delta envelope")
    return match.group(1), match.group(2)


def decode_envelope_payload(path: Path) -> bytes:
    _, payload = envelope_parts(path)
    return base64.b64decode(payload)


def parse_inner_publish_response(inner_xml: bytes) -> str:
    payload = base64.b64encode(inner_xml).decode("ascii")
    digest = teletext_delta.md5_for_payload(
        SAMPLE_CONFIG.key1, payload, SAMPLE_CONFIG.key2
    )
    envelope = (
        f'<delta-envelope userid="{SAMPLE_CONFIG.userid}" md5="{digest}">'
        f"{payload}</delta-envelope>"
    ).encode("utf-8")
    return teletext_delta.parse_publish_response(envelope, SAMPLE_CONFIG)


if __name__ == "__main__":
    unittest.main()
