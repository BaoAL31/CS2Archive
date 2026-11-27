; External-monitor brightness hotkeys (DDC/CI) — AutoHotkey v2
;
; Windows' own brightness slider/hotkeys only drive the INTERNAL panel (WMI
; WmiMonitorBrightness), which is why they do nothing to an external monitor.
; Windows has never exposed DDC brightness in Settings, so a small shim like
; this (or Twinkle Tray) is the only way to get a hotkey on an external panel.
;
; Ctrl+Alt+Up     brighter (+10)
; Ctrl+Alt+Down   dimmer (-10)
; Ctrl+Alt+0      darkest (0)
; Ctrl+Alt+9      100 (max)
; Ctrl+Alt+S      standby on/off (panel off, link stays up)

PY  := "C:\Users\jembo\anaconda3\envs\cs2archive\python.exe"
TOOL := "D:\Projects\CS2Archive\tools\monitor_ddc.py"

RunStep(delta) {
    global PY, TOOL
    Run('"' PY '" "' TOOL '" step 0 ' delta, , "Hide")
}

^!Up::RunStep("+10")
^!Down::RunStep("-10")
^!0::{
    global PY, TOOL
    Run('"' PY '" "' TOOL '" brightness 0 0', , "Hide")
}
^!9::{
    global PY, TOOL
    Run('"' PY '" "' TOOL '" brightness 0 100', , "Hide")
}
^!s::{
    global PY, TOOL
    Run('"' PY '" "' TOOL '" power 0 standby', , "Hide")
}
