/* LVGL configuration for the cap-power launcher app (LVGL v9.5). Anything not set here uses LVGL's default. */
#if 1
#ifndef LV_CONF_H
#define LV_CONF_H

#define LV_COLOR_DEPTH 16
#define LV_USE_STDLIB_MALLOC LV_STDLIB_CLIB
#define LV_USE_STDLIB_STRING LV_STDLIB_CLIB
#define LV_USE_STDLIB_SPRINTF LV_STDLIB_CLIB
#define LV_USE_OS LV_OS_NONE

#define LV_USE_LOG 1
#define LV_LOG_LEVEL LV_LOG_LEVEL_WARN
#define LV_LOG_PRINTF 1

#define LV_FONT_MONTSERRAT_12 1
#define LV_FONT_MONTSERRAT_14 1
#define LV_FONT_MONTSERRAT_16 1
#define LV_FONT_DEFAULT &lv_font_montserrat_14

#define LV_USE_THEME_DEFAULT 1
#define LV_THEME_DEFAULT_DARK 1

#ifndef CAP_APP_FBDEV
#define CAP_APP_FBDEV 1
#endif
#define LV_USE_LINUX_FBDEV CAP_APP_FBDEV
#define LV_USE_EVDEV 0               /* own evdev reader: hold-Esc-to-exit and Cardputer arrow keys */

#define LV_BUILD_EXAMPLES 0
#define LV_BUILD_DEMOS 0

#endif
#endif
