# KB884L 2.4G protocol notes (from the official KB884L Pro driver, static analysis only)

Source: `KB884L Pro Gaming Keyboard Driver-1.0.0.1.exe` (Inno Setup 6.1, unsigned) from
havitsmart.com driver center, SHA-256 965F9C4F95D9A1C0644193EECDB768083AB1E943285744DCF922DAFC1B35E3A7.
The driver was not installed or run. The DeviceDriver.exe was extracted and disassembled with dumpbin.

## Devices (driver config.xml)
- USB:  0C45:8009 MI_00, product "KB884L Pro"
- 2.4G: 0C45:FEFE MI_03, product "2.4G Wireless Receiver"   <- matches this PC's dongle
- The enumeration code keeps 65-byte-output interfaces EXCEPT usage page 0xFF59 (so dongle MI_04 is
  deliberately ignored), and 33-byte in/out interfaces as "2.4G" devices.
- Writes use hidapi-style `hid_write` (overlapped WriteFile). Reads use `hid_read_timeout`.

## Two send paths in the driver
- `0x44F450`: 65-byte report = 00 + 64-byte payload. Used for clock and lighting in BOTH USB and 2.4G mode.
- `0x44F690`: 33-byte report, then read replies up to 20x (5 ms) until reply[0]=0x55, reply[1]=req[2],
  reply[2]=req[3]. Used for 2.4G-only commands.
- `0x44F800`: like 0x44F690 but first stores the low byte of the SUM of the buffer at byte 32.

## AA-framed packets (report id first)
    00 AA cmd len off_lo off_hi 00 00 00 data[len] ...

### Clock (0x423BF0, cmd 0x34, len 10), via the 65-byte path
    00 AA 34 0A 00 00 00 00 00 | 00 scr 5A YY MM DD hh mm ss wd | AA 55 | 00...
    scr = screen combobox index + 1, YY = year % 2000, wd = wDayOfWeek (0 = Sunday)

### Lighting (0x42B170, cmd 0x23, len 16), via the 65-byte path
    00 AA 23 10 00 00 00 00 00 | mode R G B FF 00 00 00 colorful brightness speed direction 00 00 AA 55
    (if mode == 0 only the mode byte and AA 55 are set)
    Fields come from SQLite t_light_data(mode, brightness, speed, direction, colorful, color_value).
    Mode names in the language file (ids 521..540): Static, SingleOn, SingleOff, Glittering,
    Fluttering, Colourful, Breath, Spectrum, Outward, Scrolling, Rolling, Rotating, Explode, Launch,
    Ripples, Flowing, Pulsating, Tilt, Shuttle, LED Off.

### 2.4G online query (0x44F990), 33-byte path
    00 AA 10 18 00 ...      reply: 55 10 ... ; reply[24] == 2  -> "Get24GDeviceState" result 1

## Hardware results (2026-12-05, dongle 0C45:FEFE MI_03, overlapped handle)
- Online query reply: `00 55 10 18 00 00 00 00 00 40 00 00 0C 45 0C 09 80 17 01 FF FF 08 00 32 00 02 42 ...`
  -> byte 24 after 0x55 == 2 (online). AA framing confirmed.
- Clock 65-byte write (as driver): WriteFile ok, Windows wrote 33 bytes (truncated to the report size),
  reply `00 55 34 0A ... 00 01 5A 1A 0C 05 04 02 05 06 AA 55` (dongle echoes the command).
  Screen result: UPDATED (confirmed by user). Clock over 2.4G works.

- Lighting test (Static, blue 00 00 FF, colorful 0, brightness 3, speed 3, direction 0): 65-byte write,
  33 written, reply `00 55 23 10 ... 01 00 00 FF FF 00 00 00 00 03 03 00 00 00 AA 55`.
  Visual result: backlight turned solid blue (confirmed by user). Lighting over 2.4G works.

## Lighting details confirmed from the driver
- Mode value = MListBox item data = t_light_data.mode. Default rows (mode, config_func flags):
  1 Static 0x31, 2 SingleOn 0x33, 3 SingleOff 0x33, 4 Glittering 0x33, 5 Fluttering 0x33, 6 Colourful 0x03,
  7 Breath 0x33, 8 Spectrum 0x03, 9 Outward 0x33, 10 Scrolling 0x3B, 11 Rolling 0x37, 12 Rotating 0x37,
  13 Explode 0x33, 14 Launch 0x33, 15 Ripples 0x33, 16 Flowing 0x37, 17 Pulsating 0x33, 18 Tilt 0x37,
  19 Shuttle 0x33, 0 LED Off 0x00. (Same flags as kb884l_control.py MODES.)
- Defaults: direction 0, colorful 1, colour 0x0000FF (COLORREF, so R=255), brightness 3, speed 3.
- Device config: default_mode=11, brightness_max=6, speed_max=6 (MSlider::SetMaxProgress), cmd_delaytime=35 ms,
  menu_wireless light_mode=1 (lighting is offered over 2.4G), screen 160x96.
- The Apply handler (dispatch case 9) sends AA 23 alone: no 04 18 / 04 02 / 04 F0 style apply or save.

- Value ranges from the driver: brightness and speed are MSlider positions 0..max (max 6 from the config;
  MSlider::SetProgress clamps to 0..max and the driver never sets a minimum). Direction buttons store
  1, 0, 2, 3 (button ids 0x5B..0x5E), i.e. 0..3.

## kb884l_control.py (merged 2026-12-05)
- Auto order: dongle (verified) -> Pro USB 0C45:8009 (untested) -> legacy 05AC:024F (untested);
  a failing connection falls through to the next.
- App runs over 2.4G: `--sync -v` and `--mode Static --color 00ff00 -v` both got the keyboard's echo,
  and the user confirmed the screen clock and green backlight on the keyboard.
- GUI: clock sync on start and hourly; if the keyboard is asleep it retries every minute.

## Open question: which keyboard?
The dongle matches the KB884L **Pro** config (0C45:FEFE). The old driver only knows wired 05AC:024F.
If the keyboard is a Pro, its USB ID should be 0C45:8009 and the wired code in kb884l_control.py
(05AC:024F feature reports) was written for a different product. Check with the cable + hidscan.

## Not the XS75T format
The XS75T 33-byte clock packet (00 0C 10 00 00 01 5A ... XOR) was sent once to MI_03 on 2026-12-05:
WriteFile succeeded, screen did not change.

## Screen GIF upload (from KB884L Pro driver 1.0.0.1 + mui.dll, disassembled; NOT yet sent)
- Device config (embedded device.info XML): `<screen gif_headlength="256" gif_maxframes="255" gif_count="1" width="160" height="96" />`,
  `<menu ... screen="1" />` but `<menu_wireless ... screen="0" />` -> the official driver offers GIF upload ONLY over the USB cable.
- Blob: byte0 = frame count (<=255); byte 1+i = frame delay in 2 ms units ((gif_delay_cs*10 ms)/2, min 1, driver
  truncates to 8 bits); from offset 256: frames, each 160x96 RGB565 little-endian, row-major
  (value = (R&F8)<<8 | (G&FC)<<3 | B>>3; mui.dll GetImageRGB565Data 0x1003C740). Rest padded with 0xFF.
- Cable path (fn 0x422E60, send 0x44F570): HID interface whose OutputReportByteLength == 0x1009 (4105).
  Per 4096-byte chunk i of N: report `00 AA 50 i_lo i_hi N_lo N_hi 00 00 <4096 data>`; two flush reads (10 ms) before,
  Sleep 5 after write, then up to 100 reads (600 ms) until reply[0] == 0x55.
- 33-byte path (fn 0x423590, send 0x44F690), used when [obj+0x784]==2: chunk i of 28 bytes:
  `00 (0x80|i>>16) i_lo i_mid <28 data> 00`, Sleep 2 between; reply must be `55 i_lo i_mid`. Not offered for KB884L wireless.
- Driver detail: the clock packet's screen byte = LCDViewList::GetCurSel()+1 (selected GIF slot; gif_count=1, so 1).
- HARDWARE TEST 2026-12-05 (2.4G): 1 frame (1107 packets) sent with `--via dongle --gif rgb_bars.gif`; every packet
  answered `55 i_lo i_mid` (~13.5 ms/packet, 15 s), but the screen did NOT change. So over 2.4G the keyboard
  acknowledges but ignores GIF data (consistent with menu_wireless screen="0"). The GUI only offers the cable.
- Cable path: still untested (cable not available for the test). Next: read-only scan with the cable in, check for
  an 0C45:8009 interface with OutputReportByteLength 4105, then one-frame upload.
