/* cap-power-app: launcher app for the CardputerZero Cap power manager (capd).
 *
 * Shows the fitted Cap, its power and per-resource state, and lets the user change
 * Mode (Auto/On/Off), GNSS idle (Warm/Off) and Warm time. Reads /run/cap/status.txt and
 * sends changes to capd over /run/cap/ctl. Needs no root.
 *
 * Keys: Up/Down (or ; .) select, Left/Right (or , /) or Enter change, hold Esc (or `) to exit.
 * Env: LV_LINUX_FBDEV_DEVICE / APPLAUNCH_LINUX_FBDEV_DEVICE, LV_LINUX_KEYBOARD_DEVICE /
 *      APPLAUNCH_LINUX_KEYBOARD_DEVICE (set by the stock launcher and Gh0st OS).
 * Build option CAP_SCREENSHOT: render once from a status file into a PPM (no device needed).
 */
#include "lvgl.h"

#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

#define W 320
#define H 170
#define RUN_DIR "/run/cap"

/* ------------------------------------------------------------------ status model */
typedef struct {
    char name[12], state[12], users[64];
} res_t;

typedef struct {
    int ok;
    char profile[24], mode[8], gnss_mode[8], detect[64], timers[96], bat_status[16];
    int experimental, rail, warm_hold, grace, bat_ma, bat_pct, nres;
    res_t res[4];
} status_t;

static status_t st;
static const char *status_path = RUN_DIR "/status.txt";

static void read_status(void)
{
    status_t s = {0};
    FILE *f = fopen(status_path, "r");
    if (!f) {
        st.ok = 0;
        return;
    }
    char line[256];
    while (fgets(line, sizeof line, f)) {
        line[strcspn(line, "\n")] = 0;
        char *v = strchr(line, '=');
        if (!v)
            continue;
        *v++ = 0;
#define S(key, dst) if (!strcmp(line, key)) { snprintf(dst, sizeof dst, "%s", v); continue; }
#define I(key, dst) if (!strcmp(line, key)) { dst = atoi(v); continue; }
        S("profile", s.profile) S("mode", s.mode) S("GNSS_MODE", s.gnss_mode) S("detect", s.detect)
        S("timers", s.timers) S("battery_status", s.bat_status)
        I("experimental", s.experimental) I("rail", s.rail) I("WARM_HOLD", s.warm_hold)
        I("GRACE", s.grace) I("battery_ma", s.bat_ma) I("battery_pct", s.bat_pct)
        if (!strcmp(line, "res") && s.nres < 4) {
            res_t *r = &s.res[s.nres++];
            char *p1 = strchr(v, '|'), *p2 = p1 ? strchr(p1 + 1, '|') : NULL;
            if (!p1 || !p2) { s.nres--; continue; }
            *p1 = *p2 = 0;
            snprintf(r->name, sizeof r->name, "%s", v);
            snprintf(r->state, sizeof r->state, "%s", p1 + 1);
            snprintf(r->users, sizeof r->users, "%s", p2 + 1);
        }
    }
    fclose(f);
    s.ok = s.profile[0] != 0;
    st = s;
}

static int has_res(const char *name)
{
    for (int i = 0; i < st.nres; i++)
        if (!strcmp(st.res[i].name, name))
            return 1;
    return 0;
}

/* ------------------------------------------------------------------ capd control socket */
static char toast_msg[96];
static uint32_t toast_until;

static void toast(const char *msg)
{
    snprintf(toast_msg, sizeof toast_msg, "%s", msg);
    toast_until = lv_tick_get() + 2500;
}

static int capd_call(const char *json)
{
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    struct sockaddr_un a = {.sun_family = AF_UNIX};
    snprintf(a.sun_path, sizeof a.sun_path, "%s/ctl", RUN_DIR);
    if (fd < 0 || connect(fd, (struct sockaddr *)&a, sizeof a) < 0) {
        toast("Service not running: cap-power");
        if (fd >= 0) close(fd);
        return -1;
    }
    struct timeval tv = {.tv_sec = 10};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    char req[256], rep[512] = {0};
    int n = snprintf(req, sizeof req, "%s\n", json);
    if (write(fd, req, n) != n) { close(fd); toast("capd: write failed"); return -1; }
    size_t got = 0;
    while (got < sizeof rep - 1) {
        ssize_t r = read(fd, rep + got, sizeof rep - 1 - got);
        if (r <= 0) break;
        got += r;
        if (memchr(rep, '\n', got)) break;
    }
    close(fd);
    if (strstr(rep, "\"ok\": true"))
        return 0;
    char *e = strstr(rep, "\"error\": \"");
    if (e) {
        e += 10;
        char *q = strchr(e, '"');
        if (q) *q = 0;
        toast(e);
    } else {
        toast("capd: no reply");
    }
    return -1;
}

/* ------------------------------------------------------------------ settings rows */
enum { ROW_MODE, ROW_GNSS, ROW_WARM, NROWS };
static const int warm_steps[] = {60, 120, 300, 600, 900, 1800, 3600};
#define NWARM (int)(sizeof warm_steps / sizeof warm_steps[0])
static int sel;

static int row_enabled(int r)
{
    if (!st.ok) return 0;
    if (r == ROW_MODE) return 1;
    if (!has_res("gnss")) return 0;
    if (r == ROW_WARM) return !strcmp(st.gnss_mode, "warm");
    return 1;
}

static int next_row(int from, int dir)
{
    for (int i = 1; i <= NROWS; i++) {
        int r = ((from + dir * i) % NROWS + NROWS) % NROWS;
        if (row_enabled(r)) return r;
    }
    return from;
}

static void change(int row, int dir)
{
    char req[128];
    if (!row_enabled(row)) return;
    if (row == ROW_MODE) {
        static const char *m[] = {"auto", "on", "off"};
        int i = 0;
        while (i < 3 && strcmp(m[i], st.mode)) i++;
        i = ((i % 3) + dir + 3) % 3;
        snprintf(req, sizeof req, "{\"op\":\"mode\",\"mode\":\"%s\"}", m[i]);
    } else if (row == ROW_GNSS) {
        snprintf(req, sizeof req, "{\"op\":\"set\",\"key\":\"GNSS_MODE\",\"value\":\"%s\"}",
                 strcmp(st.gnss_mode, "warm") ? "warm" : "off");
    } else {
        int i = 0;
        while (i < NWARM - 1 && warm_steps[i] < st.warm_hold) i++;
        i += dir;
        if (i < 0 || i >= NWARM) return;
        snprintf(req, sizeof req, "{\"op\":\"set\",\"key\":\"WARM_HOLD\",\"value\":\"%d\"}", warm_steps[i]);
    }
    if (capd_call(req) == 0)
        read_status();
}

/* ------------------------------------------------------------------ UI */
#define C_BG     lv_color_hex(0x101418)
#define C_PANEL  lv_color_hex(0x1c2329)
#define C_SEL    lv_color_hex(0x2b6cb0)
#define C_TEXT   lv_color_hex(0xe6e9ec)
#define C_DIM    lv_color_hex(0x7d8a96)
#define C_ON     lv_color_hex(0x48bb78)
#define C_WARN   lv_color_hex(0xed8936)

static lv_obj_t *l_title, *l_batt, *l_cap, *row_box[NROWS], *row_name[NROWS], *row_val[NROWS];
static lv_obj_t *res_name[2], *res_state[2], *res_users[2], *l_foot;

static lv_obj_t *label(lv_obj_t *parent, int x, int y, const lv_font_t *font, lv_color_t c)
{
    lv_obj_t *l = lv_label_create(parent);
    lv_obj_set_pos(l, x, y);
    lv_obj_set_style_text_font(l, font, 0);
    lv_obj_set_style_text_color(l, c, 0);
    lv_label_set_text(l, "");
    return l;
}

static void build_ui(void)
{
    lv_obj_t *scr = lv_screen_active();
    lv_obj_set_style_bg_color(scr, C_BG, 0);
    lv_obj_set_scrollbar_mode(scr, LV_SCROLLBAR_MODE_OFF);
    lv_obj_remove_flag(scr, LV_OBJ_FLAG_SCROLLABLE);

    l_title = label(scr, 6, 3, &lv_font_montserrat_16, C_TEXT);
    lv_label_set_text(l_title, "Cap Power");
    l_batt = label(scr, 0, 5, &lv_font_montserrat_12, C_DIM);
    lv_obj_set_width(l_batt, W - 6);
    lv_obj_set_style_text_align(l_batt, LV_TEXT_ALIGN_RIGHT, 0);
    l_cap = label(scr, 6, 24, &lv_font_montserrat_12, C_TEXT);

    static const char *names[NROWS] = {"Mode", "GNSS when idle", "Warm time"};
    for (int i = 0; i < NROWS; i++) {
        lv_obj_t *b = lv_obj_create(scr);
        lv_obj_remove_style_all(b);
        lv_obj_set_pos(b, 4, 42 + i * 22);
        lv_obj_set_size(b, W - 8, 20);
        lv_obj_set_style_radius(b, 4, 0);
        lv_obj_set_style_bg_opa(b, LV_OPA_COVER, 0);
        row_box[i] = b;
        row_name[i] = label(b, 6, 2, &lv_font_montserrat_14, C_TEXT);
        lv_label_set_text(row_name[i], names[i]);
        row_val[i] = label(b, 0, 2, &lv_font_montserrat_14, C_TEXT);
        lv_obj_set_width(row_val[i], W - 8 - 8);
        lv_obj_set_style_text_align(row_val[i], LV_TEXT_ALIGN_RIGHT, 0);
    }
    for (int i = 0; i < 2; i++) {
        res_name[i] = label(scr, 6, 112 + i * 17, &lv_font_montserrat_12, C_TEXT);
        res_state[i] = label(scr, 70, 112 + i * 17, &lv_font_montserrat_12, C_TEXT);
        res_users[i] = label(scr, 140, 112 + i * 17, &lv_font_montserrat_12, C_TEXT);
        lv_obj_set_size(res_users[i], W - 146, 16);          /* one line; "..." when longer */
        lv_label_set_long_mode(res_users[i], LV_LABEL_LONG_MODE_DOTS);
    }
    l_foot = label(scr, 6, 152, &lv_font_montserrat_12, C_DIM);
    lv_obj_set_width(l_foot, W - 12);
    lv_label_set_long_mode(l_foot, LV_LABEL_LONG_MODE_CLIP);
}

static const char *pretty_profile(const char *p)
{
    if (!strcmp(p, "lora1262")) return "Cap LoRa-1262";
    if (!strcmp(p, "cc1101")) return "Cap CC1101";
    if (!strcmp(p, "none")) return "No Cap detected";
    return p;
}

static const char *pretty_res(const char *r)
{
    if (!strcmp(r, "gnss")) return "GNSS";
    if (!strcmp(r, "lora")) return "LoRa";
    if (!strcmp(r, "subghz")) return "Sub-GHz";
    if (!strcmp(r, "nfc")) return "NFC";
    return r;
}

/* "app:pocket-trail,auto:python3" -> "pocket-trail": show known apps by name; show other
   users (leases, holds, open devices) only when no app is listed. */
static void pretty_users(char *dst, size_t n, const char *users)
{
    char buf[64], apps[64] = "", other[64] = "";
    snprintf(buf, sizeof buf, "%s", users);
    for (char *tok = strtok(buf, ","); tok; tok = strtok(NULL, ",")) {
        int is_app = !strncmp(tok, "app:", 4);
        char *name = is_app ? tok + 4 : (!strncmp(tok, "auto:", 5) ? tok + 5 : tok);
        char *list = is_app ? apps : other;
        if (strstr(list, name)) continue;
        if (*list) strncat(list, ", ", 63 - strlen(list));
        strncat(list, name, 63 - strlen(list));
    }
    snprintf(dst, n, "%s", *apps ? apps : other);
}

static void cap_word(char *dst, size_t n, const char *s)
{
    snprintf(dst, n, "%s", s);
    if (dst[0] >= 'a' && dst[0] <= 'z') dst[0] -= 32;
}

static void refresh_ui(void)
{
    char buf[160];
    if (st.bat_pct || st.bat_ma)
        snprintf(buf, sizeof buf, "%d%%  %d mA%s", st.bat_pct, st.bat_ma,
                 strcmp(st.bat_status, "Charging") ? "" : "  " LV_SYMBOL_CHARGE);
    else
        buf[0] = 0;
    lv_label_set_text(l_batt, buf);

    if (!st.ok) {
        lv_label_set_text(l_cap, "capd is not running");
        lv_obj_set_style_text_color(l_cap, C_WARN, 0);
    } else {
        snprintf(buf, sizeof buf, "%s%s   power %s", pretty_profile(st.profile),
                 st.experimental ? " (experimental)" : "", st.rail ? "ON" : "off");
        lv_label_set_text(l_cap, buf);
        lv_obj_set_style_text_color(l_cap, st.experimental ? C_WARN : (st.rail ? C_ON : C_TEXT), 0);
    }

    for (int i = 0; i < NROWS; i++) {
        int en = row_enabled(i);
        lv_obj_set_style_bg_color(row_box[i], i == sel ? C_SEL : C_PANEL, 0);
        lv_obj_set_style_text_color(row_name[i], en ? C_TEXT : C_DIM, 0);
        lv_obj_set_style_text_color(row_val[i], en ? C_TEXT : C_DIM, 0);
        char v[32] = "-";
        if (st.ok && i == ROW_MODE) cap_word(v, sizeof v, st.mode);
        if (st.ok && i == ROW_GNSS && has_res("gnss")) cap_word(v, sizeof v, st.gnss_mode);
        if (st.ok && i == ROW_WARM && has_res("gnss")) snprintf(v, sizeof v, "%d min", st.warm_hold / 60);
        snprintf(buf, sizeof buf, en && i == sel ? LV_SYMBOL_LEFT " %s " LV_SYMBOL_RIGHT : "%s", v);
        lv_label_set_text(row_val[i], buf);
    }

    for (int i = 0; i < 2; i++) {
        int have = i < st.nres;
        res_t *r = &st.res[i];
        lv_color_t c = have && !strcmp(r->state, "active") ? C_ON : C_DIM;
        lv_label_set_text(res_name[i], have ? pretty_res(r->name) : "");
        lv_label_set_text(res_state[i], have ? r->state : "");
        char users[64];
        pretty_users(users, sizeof users, have ? r->users : "");
        lv_label_set_text(res_users[i], users);
        lv_obj_set_style_text_color(res_name[i], c, 0);
        lv_obj_set_style_text_color(res_state[i], c, 0);
        lv_obj_set_style_text_color(res_users[i], c, 0);
    }

    if (toast_until && lv_tick_get() < toast_until) {
        lv_label_set_text(l_foot, toast_msg);
        lv_obj_set_style_text_color(l_foot, C_WARN, 0);
    } else {
        toast_until = 0;
        lv_label_set_text(l_foot, LV_SYMBOL_UP LV_SYMBOL_DOWN " select   " LV_SYMBOL_LEFT LV_SYMBOL_RIGHT
                          " change   hold Esc: exit");
        lv_obj_set_style_text_color(l_foot, C_DIM, 0);
    }
}

/* ------------------------------------------------------------------ time */
static uint32_t now_ms(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint32_t)(t.tv_sec * 1000 + t.tv_nsec / 1000000);
}

#ifdef CAP_SCREENSHOT
/* ------------------------------------------------------------------ screenshot build */
static uint16_t fb[W * H];

static void flush_cb(lv_display_t *d, const lv_area_t *a, uint8_t *px)
{
    uint16_t *p = (uint16_t *)px;
    for (int y = a->y1; y <= a->y2; y++)
        for (int x = a->x1; x <= a->x2; x++)
            fb[y * W + x] = *p++;
    lv_display_flush_ready(d);
}

int main(int argc, char **argv)
{
    if (argc < 3) {
        fprintf(stderr, "usage: %s STATUS_TXT OUT.ppm [selected_row]\n", argv[0]);
        return 2;
    }
    status_path = argv[1];
    sel = argc > 3 ? atoi(argv[3]) : 0;
    lv_init();
    lv_tick_set_cb(now_ms);
    lv_display_t *d = lv_display_create(W, H);
    static uint8_t buf[W * H * 2];
    lv_display_set_buffers(d, buf, NULL, sizeof buf, LV_DISPLAY_RENDER_MODE_FULL);
    lv_display_set_flush_cb(d, flush_cb);
    build_ui();
    read_status();
    if (argc > 4) toast(argv[4]);
    refresh_ui();
    lv_refr_now(d);
    FILE *f = fopen(argv[2], "wb");
    fprintf(f, "P6\n%d %d\n255\n", W, H);
    for (int i = 0; i < W * H; i++) {
        uint16_t c = fb[i];
        uint8_t rgb[3] = {(uint8_t)((c >> 11) << 3), (uint8_t)(((c >> 5) & 0x3f) << 2), (uint8_t)((c & 0x1f) << 3)};
        fwrite(rgb, 1, 3, f);
    }
    fclose(f);
    return 0;
}

#else
/* ------------------------------------------------------------------ device build */
static volatile sig_atomic_t quit;
static void on_signal(int s) { (void)s; quit = 1; }

static const char *env2(const char *a, const char *b, const char *dflt)
{
    const char *v = getenv(a);
    if (v && *v) return v;
    v = getenv(b);
    return v && *v ? v : dflt;
}

static int open_keyboard(void)
{
    const char *p = env2("LV_LINUX_KEYBOARD_DEVICE", "APPLAUNCH_LINUX_KEYBOARD_DEVICE", NULL);
    if (p) {
        int fd = open(p, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
        if (fd >= 0) return fd;
        fprintf(stderr, "cap-power-app: cannot open %s: %s\n", p, strerror(errno));
    }
    char path[64];
    for (int i = 0; i < 16; i++) {            /* fallback: first device that has an Esc key */
        snprintf(path, sizeof path, "/dev/input/event%d", i);
        int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
        if (fd < 0) continue;
        unsigned long bits[KEY_MAX / (8 * sizeof(long)) + 1] = {0};
        if (ioctl(fd, EVIOCGBIT(EV_KEY, sizeof bits), bits) >= 0 &&
            (bits[KEY_ESC / (8 * sizeof(long))] >> (KEY_ESC % (8 * sizeof(long)))) & 1)
            return fd;
        close(fd);
    }
    return -1;
}

enum { K_NONE, K_UP, K_DOWN, K_LEFT, K_RIGHT, K_ENTER, K_ESC };

static int map_key(int code)
{
    switch (code) {
    case KEY_UP: case KEY_SEMICOLON: return K_UP;      /* Cardputer arrows are ; . , / */
    case KEY_DOWN: case KEY_DOT: return K_DOWN;
    case KEY_LEFT: case KEY_COMMA: return K_LEFT;
    case KEY_RIGHT: case KEY_SLASH: return K_RIGHT;
    case KEY_ENTER: case KEY_SPACE: case KEY_KPENTER: return K_ENTER;
    case KEY_ESC: case KEY_GRAVE: return K_ESC;
    default: return K_NONE;
    }
}

int main(void)
{
    signal(SIGTERM, on_signal);
    signal(SIGINT, on_signal);
    lv_init();
    lv_tick_set_cb(now_ms);
    const char *fbdev = env2("LV_LINUX_FBDEV_DEVICE", "APPLAUNCH_LINUX_FBDEV_DEVICE", "/dev/fb0");
    lv_display_t *disp = lv_linux_fbdev_create();
    if (lv_linux_fbdev_set_file(disp, fbdev) != LV_RESULT_OK) {
        fprintf(stderr, "cap-power-app: cannot use framebuffer %s\n", fbdev);
        return 1;
    }
    int kfd = open_keyboard();
    if (kfd < 0)
        fprintf(stderr, "cap-power-app: no keyboard found; display only\n");

    build_ui();
    read_status();
    refresh_ui();

    uint32_t last_status = now_ms(), esc_down = 0;
    while (!quit) {
        struct input_event ev;
        while (kfd >= 0 && read(kfd, &ev, sizeof ev) == (ssize_t)sizeof ev) {
            if (ev.type != EV_KEY) continue;
            int k = map_key(ev.code);
            if (k == K_ESC) {
                if (ev.value == 1) { esc_down = now_ms(); toast("Hold Esc to exit"); refresh_ui(); }
                else if (ev.value == 0) { esc_down = 0; toast_until = 0; refresh_ui(); }
                continue;
            }
            if (ev.value == 0 || k == K_NONE) continue;          /* press (1) and auto-repeat (2) */
            if (k == K_UP || k == K_DOWN)
                sel = next_row(sel, k == K_UP ? -1 : 1);
            else {
                if (row_enabled(sel)) {
                    lv_label_set_text(l_foot, "Working...");
                    lv_refr_now(disp);
                }
                change(sel, k == K_LEFT ? -1 : 1);
            }
            refresh_ui();
        }
        if (esc_down && now_ms() - esc_down >= 700)
            break;
        if (now_ms() - last_status >= 1000) {
            read_status();
            if (!row_enabled(sel)) sel = next_row(sel, 1);
            refresh_ui();
            last_status = now_ms();
        }
        uint32_t idle = lv_timer_handler();
        usleep((idle > 20 ? 20 : idle) * 1000);
    }
    /* leave a blank panel for the launcher */
    lv_obj_clean(lv_screen_active());
    lv_refr_now(disp);
    return 0;
}
#endif
