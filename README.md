# srtsnip

An interactive terminal editor for SRT subtitles. It works on plain `.srt`
files and on `.mkv` files with embedded SubRip subtitle tracks. MKV files are
remuxed without re-encoding, so the video and audio are left untouched.

## Requirements

- Python 3.12+ on Linux or macOS
- [ffmpeg](https://ffmpeg.org/) (including `ffprobe`) on your `PATH`, needed
  only for MKV files. srtsnip checks for it at startup and suggests the
  install command for your system if it's missing.

## Install

```sh
pipx install git+https://github.com/rdefeo/srtsnip.git     # or, from a clone:  pipx install .
```

This puts a `srtsnip` command on your PATH. You can also run the script
directly: `./srtsnip.py FILE`.

## Usage

```sh
srtsnip movie.srt
srtsnip movie.mkv              # choose a subtitle track if there are several
srtsnip movie.mkv --track 2    # edit the 2nd subtitle track directly
```

| Key            | Action                                                  |
|----------------|---------------------------------------------------------|
| Up/Down, PgUp/PgDn | Move the highlight                                    |
| `b` / `e`      | Jump to the beginning / end                             |
| `d`            | Delete the highlighted subtitle (the rest are re-numbered) |
| `u`            | Undo the last delete                                    |
| `s` or `/`     | Search: filters the list as you type. Enter keeps the filter, Esc clears it |
| `w`            | Write changes to disk                                   |
| `q`            | Quit (warns if there are unsaved changes)               |

### Colors

srtsnip follows the [NO_COLOR](https://no-color.org/) convention. If the
`NO_COLOR` environment variable is set to any non-empty value, the interface
uses only bold and reverse video, with no color:

```sh
NO_COLOR=1 srtsnip movie.srt
```

### How MKV files are written

Pressing `w` remuxes the file into a temporary copy in the same folder, checks
it, and then replaces the original. Make sure you have free space roughly equal
to the file's size. The subtitle track you edit becomes the file's default
subtitle track. Other tracks, chapters and attachments are kept as they were.

Only SubRip (text) tracks can be edited. ASS/SSA and image-based tracks (PGS,
VobSub) are shown but can't be selected.
