# vidshrink

Recursively compress every video in a source directory to a target resolution
and write the results to a target directory with the same folder structure and
file names. A thin wrapper around `ffmpeg`/`ffprobe`; Python 3.10+ standard
library only.

```
vidshrink.py SOURCE TARGET [-r RES] [-c CODEC] [-q CRF] [-p PRESET]
             [-a copy|aac|opus] [-j JOBS] [-i EXT] [-x EXT] [-k] [-f] [-n]
```

```sh
./vidshrink.py ~/Videos /mnt/backup/Videos              # 720p, same codec as each source
./vidshrink.py ~/Videos out -r 1080 -c hevc -q 26 -p slow
./vidshrink.py ~/Videos out -r 1280x720 -n              # dry run
./vidshrink.py ~/Videos out -i mp4                      # only .mp4 files
./vidshrink.py ~/Videos out -x wmv,avi                  # everything except these
```

## Parameters

| Parameter | Example values | Default | Explanation |
|---|---|---|---|
| `SOURCE` | `~/Videos` | required | Directory that is scanned recursively for videos. |
| `TARGET` | `/mnt/backup/Videos` | required | Directory the compressed videos are written to, mirroring the folder structure and file names of `SOURCE`. Created if missing. |
| `-r`, `--resolution` | `480`, `720`, `1080p`, `1280x720` | `720` | A single number caps the shorter side of the video; `WxH` fits the video inside that box. Aspect ratio is kept and videos are never upscaled. |
| `-c`, `--codec` | `keep`, `h264`, `hevc`, `av1`, `vp9` | `keep` | Video codec. `keep` re-encodes each file with the codec it already uses. |
| `-q`, `--crf` | `18`, `23`, `28`, `32` | h264 `23`, hevc `28`, av1 `32`, vp9 `32` | Quality value; lower means better quality and larger files. The scale depends on the codec. Files that stay MPEG-4, MPEG-2 or Theora use a different kind of scale, so `-q` is ignored for them (the log line says so). |
| `-p`, `--preset` | `veryfast`, `fast`, `medium`, `slow`, `veryslow`, `8` | encoder default | Speed preset; slower presets give smaller files at the same quality. Names work for H.264, HEVC and AV1 (translated to the nearest SVT-AV1 preset: `veryfast` 10, `fast` 8, `medium` 6, `slow` 4, `veryslow` 2). A number `0` (slowest) to `13` (fastest) sets the AV1 preset directly and is ignored for other codecs. Not used for VP9. |
| `-a`, `--audio` | `copy`, `aac`, `opus` | `copy` | `copy` keeps the audio untouched; `aac` or `opus` re-encodes it. |
| `--audio-bitrate` | `64k`, `96k`, `128k`, `192k` | `128k` | Audio bitrate, only used with `-a aac` or `-a opus`. |
| `-j`, `--jobs` | `1`, `2`, `4` | `1` | Number of files encoded in parallel. ffmpeg already uses all cores for one file, so higher values mainly help with many small videos. |
| `-i`, `--include` | `mp4`, `mp4,mkv`, `-i mp4 -i mov` | all common video extensions | Only process files with these extensions. Case-insensitive, comma-separated or repeated. `-e` / `--ext` is an alias. |
| `-x`, `--exclude` | `wmv`, `wmv,avi` | none | Ignore files with these extensions. Can be combined with `-i`. |
| `-k`, `--keep-smaller` | (flag) | off | If the encoded file is not smaller than the original, copy the original to `TARGET` instead. The copy is byte-identical, so its resolution, codec and metadata are those of the source. |
| `-f`, `--overwrite` | (flag) | off | Re-encode files that already exist in `TARGET` instead of skipping them. |
| `-n`, `--dry-run` | (flag) | off | List what would be encoded without writing anything. |
| `-h`, `--help` | (flag) | | Show the built-in help and exit. |

Extensions processed by default: `mp4`, `m4v`, `mov`, `mkv`, `webm`, `avi`,
`wmv`, `flv`, `mpg`, `mpeg`, `ts`, `mts`, `m2ts`, `3gp`, `ogv`.

## Behaviour

- **Resolution** – `-r 720` caps the *shorter* side at 720 px, so landscape and
  portrait videos both become "720p". `-r 1280x720` fits the video inside that
  box instead. Aspect ratio is always preserved, videos are never upscaled, and
  rotation flags are baked in.
- **Encoding** – by default each file is re-encoded with the codec it already
  uses (H.264, HEVC, AV1, VP9, VP8, MPEG-4, MPEG-2, Theora). Anything else
  falls back to H.264 (VP9 for `.webm`, Theora for `.ogv`). Force one codec
  for everything with `-c`. Quality is CRF-based; override with `-q`.
- **Container limits** – output keeps the container of the source, and not
  every container can hold every codec. If the codec chosen with `-c` does not
  fit (e.g. HEVC in `.webm`), the file is encoded with its own codec instead,
  or the container's default; if the `-a` codec does not fit (e.g. AAC in
  `.webm`, Opus in `.avi`), the audio is copied. The log line says so.
- **Audio / subtitles** – copied untouched unless `-a aac` or `-a opus` is given.
- **Metadata** – all global and per-stream tags are removed (title, GPS
  location, device, creation time, encoder tags, ...). Only the language of
  audio and subtitle tracks is kept. Chapter markers survive, their titles do
  not. Cover art and data streams are dropped.
- **Never bigger** – with `-k`, a file whose encode comes out the same size
  or larger than the source (typical for small, already well-compressed
  videos) is replaced by an untouched copy of the original and reported as
  `copy`. Such a copy still contains the original metadata.
- **Resumable** – files already present in the target are skipped (`-f` to
  redo them). Output is written to a hidden temp file and renamed on success,
  so an interrupted run never leaves a half-written video behind.
- **Progress** – every file gets its own line, numbered `[3/12]`. In a
  terminal, each file currently being encoded shows a live line with percent,
  encoding speed, elapsed time and ETA (one line per parallel job with `-j`),
  which is replaced by an `ok` / `FAIL` line when it finishes. When the output
  is piped or redirected, a plain `run` line is printed at the start of each
  file instead.

  ```
  ok    [1/3] holiday/beach.mp4 [h264] 106.6 MiB -> 38.3 MiB (36%) in 0:13
  run   [2/3] holiday/hike.mp4 [h264]  42%  1.80x  elapsed 0:21  ETA 0:32
  ```
- **Which files** – by default all common video extensions are processed.
  `-i mp4,mkv` restricts the run to those extensions, `-x wmv,avi` ignores
  some; both are case-insensitive, repeatable and can be combined. Output
  files always keep the extension (and container) of the original.
- Non-video files are ignored. Exit status is `1` if any file failed.

## Install

```sh
ln -s "$PWD/vidshrink.py" ~/.local/bin/vidshrink
```
