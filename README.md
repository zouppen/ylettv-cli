# ylettv-cli

`ylettv-cli` is a clean-room implementation of Teksti-TV editori, a
Java application for teletext editing, currently supporting page download and upload.

It uses the same `.ep1` page file format used in the original editor.

The client signs Delta envelopes with the following, somewhat legacy scheme:

```text
md5(key1 + base64_payload + key2)
```

Response envelopes are verified with the same algorithm before the page is decoded or written.

## Configuration

Create a config file from `config.example.ini` and fill in the values provided
for your teletext service:

```ini
[delta]
endpoint = https://example.com/path/to/delta.php
userid = your-user-id
service = your-service-name
key1 = your-key1
key2 = your-key2

[publish]
username = your-publish-username
targets = tv1,tv2,web
display_seconds = 15

[edit_tf]
base_url = https://edit.tf/
charset = 2
```

The application tries to be identifiable and uses `User-Agent:
ylettv-cli/VERSION` in HTTP requests.

The `[publish]` section is required only for uploading pages. `targets`
contains the comma-separated target elements sent in the upload request.
The key `display_seconds` is serialized as the Delta `<time>` field.

**Reverse-engineering note**: Actual meaning of the `<time>` field is not
clear to me and I guessed it might be the display duration of that subpage.
Also, targets `tv1` and `tv2` are clearly from era before digital TV, since
in DVB multiplex Yle channels share the same teletext PID for all channels.

The `[edit_tf]` section is optional. `base_url` defaults to `https://edit.tf/`
and is used when generating edit.tf URLs. `charset` defaults to `2`, the
Finnish/Swedish edit.tf character set metadata.


## Usage

Download page 590, subpage 3:

```bash
./ylettv-cli --config config.ini get --page 590 --subpage 3 --file page.ep1
```

Upload page 590, subpage 3:

```bash
./ylettv-cli --config config.ini put --page 590 --subpage 3 --file page.ep1
```

Download page 590, subpage 3 as an edit.tf URL:

```bash
./ylettv-cli --config config.ini get-etf --page 590 --subpage 3
```

Upload page 590, subpage 3 from an edit.tf URL:

```bash
./ylettv-cli --config config.ini put-etf --page 590 --subpage 3 --url 'https://edit.tf/#2:...'
```

The subpage number is zero-padded in the request, so `--subpage 3` is
sent as `590-03`.

The `get` command writes `--file`; the `put` command reads `--file`. Successful
uploads print the returned publish reference.

The `get-etf` command prints a URL; the `put-etf` command reads the page data
from the URL fragment. The edit.tf character set marker is used for editor
display; the known Yle upload XML has no separate character set field.

## Output

The output file is a 1008-byte `.ep1` file:

- 6-byte `.ep1` prefix
- 25 fixed-width teletext rows of 40 bytes
- 2-byte suffix

The received page rows are preserved as returned by the server, including the
date/header row.

## Tests

Run the fixture tests with:

```bash
python3 -m unittest discover -v
```
