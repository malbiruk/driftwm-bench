-- The config Hyprland ships, then the changes.
dofile("/usr/share/hypr/hyprland.lua")

hl.monitor({ output = "", mode = "1920x1080@60", position = "0x0", scale = 1 })

hl.config({
    misc = {
        disable_hyprland_logo = true,
        background_color = "rgba(000000ff)",
        disable_splash_rendering = true,
        disable_watchdog_warning = true,
        disable_xdg_env_checks = true,
        disable_hyprland_guiutils_check = true,
    },
    ecosystem = {
        no_update_news = true,
        no_donation_nag = true,
    },
})

local function place(class, width, height, x, y)
    hl.window_rule({
        name = class,
        match = { class = "^" .. class .. "$" },
        float = true,
        size = { width, height },
        move = { x, y },
    })
end

place("bench-term-1", 800, 450, 120, 60)
place("bench-term-2", 800, 450, 1000, 60)
place("bench-term-3", 800, 450, 120, 570)
place("bench-clock", 800, 450, 1000, 570)
place("bench-video", 1280, 720, 320, 180)
place("bench-beside", 300, 450, 10, 315)
place("bench-square", 640, 360, 640, 360)
