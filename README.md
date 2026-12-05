# KB884L Control

A small, unofficial Windows app for the **Havit KB884L / KB884L Pro** keyboard (the one with the little TFT screen).
It replaces the official driver for everyday things:

- **RGB lighting**: all 19 effects, colour, brightness, speed, direction
- **Rainbow / Christmas colours**: Christmas colours switches red → green → white with no colours in between
- **Screen clock sync**: on start, every hour, and optionally when Windows starts
- **Christmas theme** for the window, plus a "twinkle" colour cycle
- **Screen GIF upload**: by USB cable only (see the status below)

Works over the **2.4G receiver** and the **USB cable**, and picks the connection automatically.

![screenshot](gui_christmas_preview.png)

## Download

Get `KB884L Control.exe` from the [Releases](../../releases) page and double-click it. Nothing to install, and no Python needed.

Close the official Havit driver first, because only one program can talk to the keyboard at a time.

## Run from source

Needs Python 3 on Windows and uses only the standard library.

```
python kb884l_control.py                 # the app
python kb884l_control.py --sync          # sync the screen clock and exit
python kb884l_control.py --mode Breath --color ff0000 --brightness 4
python kb884l_control.py --gif my.gif    # upload a GIF to the screen (USB cable)
python kb884l_control.py --list          # show the keyboard / receiver interfaces found
python kb884l_control.py --dry-run ...   # print the packets instead of sending them
```

Build the single-file exe with `pip install pyinstaller`, then `python build_exe.py`. The output is `dist\KB884L Control.exe`.

## Status

| Feature | 2.4G receiver | USB cable |
|---|---|---|
| Lighting | tested ✔ | untested |
| Clock sync | tested ✔ | untested |
| Screen GIF | the keyboard confirms the data but ignores it | untested (the official driver's method) |

## How it works

The app only sends packets the official **KB884L Pro driver 1.0.0.1** sends. The protocol was worked out by disassembling that driver, and [PROTOCOL_24G_NOTES.md](PROTOCOL_24G_NOTES.md) has the details.

This repository contains no Havit code or files.

## License

[MIT](LICENSE)

## Disclaimer

This is an unofficial project, not affiliated with or endorsed by Havit. Use it at your own risk.
