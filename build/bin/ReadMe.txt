build/bin - the programs that go into the compiled build (the rest of this folder is not in git)

ffmpeg, ffprobe   video previews and HLS
a RAR tool        7z (7-Zip) or UnRAR, for reading .rar archives

They are far too big for git (about 110 to 180 MB each), so .gitignore keeps everything in this
folder except this file. You normally do nothing: `python build/build.py` runs
`python build/fetch_tools.py` first and downloads what is missing, pinned and SHA-256 checked:

  Windows x64   ffmpeg + ffprobe   Gyan.dev "essentials" 9.1
                7z.exe + 7z.dll    the official 7-Zip MSI, unpacked with `msiexec /a` (nothing is installed)
  Linux x64     ffmpeg + ffprobe   BtbN GPL build (needs glibc)
  Linux arm64   ffmpeg + ffprobe   BtbN GPL build
                7zz                the official static 7-Zip

Your own file always wins: put ffmpeg(.exe), ffprobe(.exe) and a RAR tool in here and nothing is
downloaded for it. An installed 7-Zip or WinRAR is found too (winget install --id 7zip.7zip -e, or
winget install --id RARLab.WinRAR -e; on Linux the distribution's ffmpeg and p7zip / unrar).

  python build/fetch_tools.py                  download what is missing
  python build/fetch_tools.py --offline        use only what is here or already downloaded
  python build/fetch_tools.py --verify-sources check every pinned download, for every platform

Licences: the ffmpeg builds are GPL. A zip or tar.gz you publish that contains them has to come
with the source or a link to it. 7-Zip is LGPL with the unRAR licence restriction on its RAR code.
Bundle only UnRAR.exe from a WinRAR install, never the rest of WinRAR.
