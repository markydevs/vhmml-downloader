# vHMML Downloader

Save a vHMML manuscript as a PDF and keep the original page images. Paste several links to get one PDF per manuscript.

## Get started

1. [Download the ZIP](https://github.com/markydevs/vhmml-downloader/archive/refs/heads/main.zip) and extract it.
2. Install [Python 3.11 or newer](https://www.python.org/downloads/) with Tcl/Tk if needed. On Linux, install `python3-tk` and `python3-venv`.
3. Open the launcher in the extracted folder. The first launch installs dependencies automatically.

| macOS | Windows | Linux |
| --- | --- | --- |
| Double-click `Start-Mac.command` | Double-click `Start-Windows.bat` | Run `sh Start-Linux.sh` |

Copy a [Reading Room link](https://w3id.org/vhmml/readingRoom/view/501579) or a vHMML IIIF manifest link. Choose **Paste & preview**, check the title and page count, then **Download**.

Find your files in **Downloads → vHMML Downloads**. To resume, use the same links and folder.

<details>
<summary>When a manuscript requires sign-in</summary>

Open **Sign in** and choose **Separate browser**. Sign in on vHMML, keep that window open, then click **Use this login** in the downloader.

If verification fails, click **Stop**. Choose **Open Reading Room** to sign in with your usual browser, then follow **Import login**. Treat the cookie like a password. Never share it. The app keeps your session in memory until you quit or it expires.

</details>

<details>
<summary>Troubleshooting</summary>

- **Mac launcher won't open?** Type `bash ` with a trailing space in Terminal, drag in `Start-Mac.command`, and press Return.
- **Link won't preview?** Copy the viewer’s **IIIF Link** from its information panel. Use the full URL. Each page must have one image.
- **Download interrupted?** Retry with the same folder. Verified images are reused. **Details** shows any failures.
- **Still stuck?** [Report an issue](https://github.com/markydevs/vhmml-downloader/issues/new/choose) with **Copy diagnostics**. Leave out cookies and request headers.

</details>

<details>
<summary>Command line</summary>

```sh
python3 bootstrap.py --cli "https://w3id.org/vhmml/readingRoom/view/501579"
```

On Windows, use `py -3` in place of `python3`. Add `--list` for a preview, `--images-only` to skip the PDF, or `--help` for all options.

</details>

Use only images you have permission to download. This independent project is unaffiliated with HMML. [AGPL-3.0-or-later](LICENSE) · [Contributing](.github/CONTRIBUTING.md)
