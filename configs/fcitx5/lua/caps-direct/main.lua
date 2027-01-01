local fcitx = require("fcitx")

local BLOCK_MODS = fcitx.KeyState.Ctrl
    | fcitx.KeyState.Alt
    | fcitx.KeyState.Super
    | fcitx.KeyState.Super2
    | fcitx.KeyState.Hyper
    | fcitx.KeyState.Meta

local KEY_CAPS_LOCK = 0xffe5

local ledPaths = {}
local capsOn = false

local function scanCapsLeds()
    local paths = {}
    for i = 0, 63 do
        local p = "/sys/class/leds/input" .. i .. "::capslock/brightness"
        local f = io.open(p, "r")
        if f then
            f:close()
            paths[#paths + 1] = p
        end
    end
    ledPaths = paths
end

local function refreshCapsState()
    if #ledPaths == 0 then
        scanCapsLeds()
    end
    for _, p in ipairs(ledPaths) do
        local f = io.open(p, "r")
        if f then
            local v = f:read(1)
            f:close()
            if v == "1" then
                capsOn = true
                return true
            end
        end
    end
    capsOn = false
    return false
end

scanCapsLeds()
refreshCapsState()

function capsDirectOnFocusIn()
    refreshCapsState()
end

function capsDirectOnKeyEvent(sym, state, release)
    -- Re-sync Caps Lock LED state when Caps Lock itself is pressed/released
    if sym == KEY_CAPS_LOCK then
        if not release then
            scanCapsLeds()
        end
        refreshCapsState()
        return false
    end

    if release then
        return false
    end

    -- Never interfere with Ctrl/Alt/Super shortcuts
    if (state & BLOCK_MODS) ~= 0 then
        return false
    end

    -- Only apply when Chinese Pinyin input method is active
    if fcitx.currentInputMethod() ~= "pinyin" then
        return false
    end

    -- Uppercase A-Z: verify live Caps Lock LED state (zero overhead during normal lowercase typing)
    if sym >= 0x41 and sym <= 0x5a then
        if refreshCapsState() then
            fcitx.commitString(string.char(sym))
            return true
        end
        return false
    end

    -- Lowercase a-z (e.g. holding Shift while Caps Lock is on)
    if sym >= 0x61 and sym <= 0x7a then
        if capsOn and refreshCapsState() then
            fcitx.commitString(string.char(sym))
            return true
        end
        return false
    end

    return false
end

fcitx.watchEvent(fcitx.EventType.FocusIn, "capsDirectOnFocusIn")
fcitx.watchEvent(fcitx.EventType.KeyEvent, "capsDirectOnKeyEvent")
fcitx.log("caps-direct loaded; detected " .. tostring(#ledPaths) .. " capslock LED(s)")
