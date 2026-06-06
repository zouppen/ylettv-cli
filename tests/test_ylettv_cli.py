import base64
import re
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

import teletext_delta


ROOT = Path(__file__).resolve().parents[1]
REQUEST_CAPTURE = ROOT / "example_data" / "read" / "01-http-request.txt"
RESPONSE_CAPTURE = ROOT / "example_data" / "read" / "02-http-response.txt"
SAMPLE_EP1 = ROOT / "example_data" / "page.ep1"

SAMPLE_CONFIG = teletext_delta.DeltaConfig(
    endpoint="https://example.invalid/path/to/delta.php",
    userid="your-user-id",
    service="your-service-name",
    key1="your-key1",
    key2="your-key2",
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

    def test_decode_response_rows(self):
        response = RESPONSE_CAPTURE.read_bytes()

        inner_xml = teletext_delta.parse_delta_envelope(response, SAMPLE_CONFIG)
        rows = teletext_delta.extract_page_rows(inner_xml)

        self.assertEqual(teletext_delta.ROW_COUNT, len(rows))
        self.assertTrue(all(len(row) == teletext_delta.ROW_WIDTH for row in rows))
        self.assertEqual(b" " * 40, rows[0])
        self.assertIn(b"(ttvsys)", rows[1])
        self.assertEqual(b"\x07                                   3/11", rows[2])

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


if __name__ == "__main__":
    unittest.main()
