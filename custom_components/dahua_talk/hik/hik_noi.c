/*
 * hik_noi — speak to Hikvision / EZVIZ camera speakers via HCNetSDK (device port 8000).
 *
 * Why this C helper exists: Home Assistant containers (including HA OS) run Alpine (musl) and cannot
 * load HCNetSDK (built for glibc). This binary links against glibc and runs via the bundled glibc
 * loader:  ld-linux-x86-64.so.2 --library-path <glibc>:<sdk> hik_noi IP PORT USERNAME
 * Source included for reproducible rebuilds:  gcc -O2 -o hik_noi hik_noi.c -ldl
 *
 * Protocol with the integration:
 *   env HIK_LIB = HCNetSDK lib directory, HIK_MK = password (EZVIZ verification code),
 *       HIK_NGHI = idle seconds (channel closed) before logging out and exiting (default 60)
 *   status pipe (fd in HIK_BAO_FD, default 3), one message per line:
 *       "SAN <codec> <rate>" logged in  |  "OK" channel open  |  "DONG" channel closed
 *       "LOI <message>" error (exits after login LOI; on mid-turn LOI — send failure or
 *       EXCEPTION_AUDIOEXCHANGE — the channel is closed while keeping login for the next turn)
 *   stdin: each message = 4-byte big-endian length + payload
 *       0xFFFFFFFF = open voice channel; n > 0 = one audio frame; 0 = drain buffer and close channel
 *       stdin EOF = close channel (if open), logout, exit
 *   Codecs: AAC (1024-sample ADTS frame) or G711U / G711A (160-byte frame = 20 ms at 8 kHz)
 *
 * Why keep login across turns: measured 2026-09-29 on H6C, login takes 0.6-1.3 s and logout 0.5 s,
 * while opening a channel takes 0.02-0.27 s. Re-logging per turn queues intercom audio and adds lag.
 *
 * Verified 2026-09-28 on EZVIZ H6C: port 8000 login works, camera reports 16 kHz AAC, sending ADTS
 * frames every 64 ms plays cleanly. SDK prints noise to stdout, so status uses dedicated fd 3.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

typedef struct { char sPath[256]; unsigned char byRes[128]; } SdkPath;
typedef struct {
    char sDeviceAddress[129]; unsigned char byUseTransport; unsigned short wPort;
    char sUserName[64]; char sPassword[64]; void *cbLoginResult; void *pUser; int bUseAsynLogin;
    unsigned char byProxyType, byUseUTCTime, byLoginMode, byHttps; int iProxyID;
    unsigned char byVerifyMode; unsigned char byRes3[119];
} LoginInfo;
typedef struct {
    unsigned char byAudioEncType, byAudioSamplingRate, byAudioBitRate, byres[4], bySupport;
} AudioComp;

typedef int (*f_int)(void);
typedef int (*f_setcfg)(int, void *);
typedef int (*f_conn)(unsigned, unsigned);
typedef int (*f_login)(LoginInfo *, unsigned char *);
typedef int (*f_id)(int);
typedef unsigned (*f_err)(void);
typedef int (*f_comp)(int, AudioComp *);
typedef void (*cb_t)(int, char *, unsigned, unsigned char, void *);
typedef int (*f_start)(int, unsigned, cb_t, void *);
typedef int (*f_send)(int, char *, unsigned);
typedef void (*cb_ngoai_le)(unsigned, int, int, void *);
typedef int (*f_exc)(unsigned, void *, cb_ngoai_le, void *);

static FILE *bao;
/* Issue #2 (2026-09-30): camera disconnected mid-track while the helper kept sending for 44 min
 * without checking NET_DVR_VoiceComSendData or listening for voice exceptions. SDK invokes this
 * callback from its own thread; the main loop checks the flag. */
#define EXCEPTION_AUDIOEXCHANGE 0x8001
static volatile int kenh_hong = -1;                        /* voice lHandle flagged failed by SDK */

static void ngoai_le(unsigned loai, int uid, int h, void *u) {
    (void)uid; (void)u;
    if (loai == EXCEPTION_AUDIOEXCHANGE) kenh_hong = h;
}

static void bo_mic(int h, char *b, unsigned n, unsigned char f, void *u) {
    (void)h; (void)b; (void)n; (void)f; (void)u;           /* discard camera mic audio callback */
}

static int doc_du(unsigned char *buf, size_t n) {
    size_t da = 0;
    while (da < n) {
        ssize_t r = read(0, buf + da, n - da);
        if (r <= 0) return 0;
        da += (size_t)r;
    }
    return 1;
}

static double bay_gio(void) {
    struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec / 1e9;
}

static void ngu(double giay) {
    if (giay <= 0) return;
    struct timespec t = { (time_t)giay, (long)((giay - (time_t)giay) * 1e9) };
    nanosleep(&t, NULL);
}

#define SYM(kieu, ten) kieu ten = (kieu)dlsym(sdk, #ten); if (!ten) { fprintf(bao, "LOI thiếu hàm " #ten "\n"); return 2; }

int main(int argc, char **argv) {
    const char *fd_bao = getenv("HIK_BAO_FD");            /* status pipe fd, defaults to 3 */
    bao = fdopen(fd_bao ? atoi(fd_bao) : 3, "w");
    if (!bao) return 9;
    setvbuf(bao, NULL, _IOLBF, 0);
    if (argc < 4) { fprintf(bao, "LOI thiếu tham số\n"); return 1; }
    const char *lib = getenv("HIK_LIB"), *mk = getenv("HIK_MK");
    if (!lib || !mk) { fprintf(bao, "LOI thiếu HIK_LIB / HIK_MK\n"); return 1; }
    char duong[1024];
    const char *truoc[] = {"libcrypto.so.1.1", "libssl.so.1.1", "libhpr.so", "libHCCore.so"};
    for (int i = 0; i < 4; i++) {
        snprintf(duong, sizeof duong, "%s/%s", lib, truoc[i]);
        if (access(duong, R_OK) == 0) dlopen(duong, RTLD_NOW | RTLD_GLOBAL);
    }
    snprintf(duong, sizeof duong, "%s/libhcnetsdk.so", lib);
    void *sdk = dlopen(duong, RTLD_NOW | RTLD_GLOBAL);
    if (!sdk) { fprintf(bao, "LOI không nạp được HCNetSDK (%s)\n", dlerror()); return 2; }
    SYM(f_setcfg, NET_DVR_SetSDKInitCfg) SYM(f_int, NET_DVR_Init) SYM(f_conn, NET_DVR_SetConnectTime)
    SYM(f_login, NET_DVR_Login_V40) SYM(f_err, NET_DVR_GetLastError) SYM(f_comp, NET_DVR_GetCurrentAudioCompress)
    SYM(f_start, NET_DVR_StartVoiceCom_MR_V30) SYM(f_send, NET_DVR_VoiceComSendData)
    SYM(f_id, NET_DVR_StopVoiceCom) SYM(f_id, NET_DVR_Logout) SYM(f_int, NET_DVR_Cleanup)
    f_exc dat_ngoai_le = (f_exc)dlsym(sdk, "NET_DVR_SetExceptionCallBack_V30");   /* optional; falls back to send result */

    SdkPath p; memset(&p, 0, sizeof p); snprintf(p.sPath, sizeof p.sPath, "%s/", lib);
    NET_DVR_SetSDKInitCfg(2, &p);
    NET_DVR_Init();
    if (dat_ngoai_le) dat_ngoai_le(0, NULL, ngoai_le, NULL);
    NET_DVR_SetConnectTime(5000, 1);
    LoginInfo li; memset(&li, 0, sizeof li);
    snprintf(li.sDeviceAddress, sizeof li.sDeviceAddress, "%s", argv[1]);
    li.wPort = (unsigned short)atoi(argv[2]);
    snprintf(li.sUserName, sizeof li.sUserName, "%s", argv[3]);
    snprintf(li.sPassword, sizeof li.sPassword, "%s", mk);
    unsigned char dev[1024];
    int uid = NET_DVR_Login_V40(&li, dev);
    if (uid < 0) {
        fprintf(bao, "LOI đăng nhập cổng %s không được (mã %u)\n", argv[2], NET_DVR_GetLastError());
        NET_DVR_Cleanup(); return 3;
    }
    AudioComp ac; memset(&ac, 0, sizeof ac);
    NET_DVR_GetCurrentAudioCompress(uid, &ac);
    const char *ma = ac.byAudioEncType == 1 ? "G711U" : ac.byAudioEncType == 2 ? "G711A"
                   : (ac.byAudioEncType == 7 || ac.byAudioEncType == 12) ? "AAC" : NULL;
    int tan_so_bang[] = {16000, 16000, 32000, 48000, 44100, 8000};
    int tan_so = ac.byAudioSamplingRate < 6 ? tan_so_bang[ac.byAudioSamplingRate] : 16000;
    if (ma && strcmp(ma, "AAC")) tan_so = 8000;
    if (!ma) {
        fprintf(bao, "LOI camera đòi mã đàm thoại chưa hỗ trợ (%u)\n", ac.byAudioEncType);
        NET_DVR_Logout(uid); NET_DVR_Cleanup(); return 4;
    }
    fprintf(bao, "SAN %s %d\n", ma, tan_so);
    const char *nghi_s = getenv("HIK_NGHI");
    int nghi_ms = (nghi_s ? atoi(nghi_s) : 60) * 1000;
    int aac = !strcmp(ma, "AAC");
    static unsigned char khung[65536];
    int h = -1;
    double t0 = -1, da_phat = 0;
    for (;;) {
        if (h < 0) {                                       /* channel closed: wait for command or exit on idle timeout */
            struct pollfd pf = { 0, POLLIN, 0 };
            if (poll(&pf, 1, nghi_ms) <= 0) break;
        }
        unsigned char dau[4];
        if (!doc_du(dau, 4)) break;
        uint32_t n = ((uint32_t)dau[0] << 24) | ((uint32_t)dau[1] << 16) | ((uint32_t)dau[2] << 8) | dau[3];
        if (n == 0xFFFFFFFFu) {                            /* open channel */
            if (h < 0) { kenh_hong = -1; h = NET_DVR_StartVoiceCom_MR_V30(uid, 1, bo_mic, NULL); }
            if (h < 0) fprintf(bao, "LOI camera không mở kênh đàm thoại (mã %u)\n", NET_DVR_GetLastError());
            else fprintf(bao, "OK\n");
            t0 = -1; da_phat = 0;
            continue;
        }
        if (n == 0) {                                      /* drain buffered audio and close channel */
            if (h >= 0) {
                if (t0 >= 0) ngu(t0 + da_phat - bay_gio() + 0.5);
                NET_DVR_StopVoiceCom(h);
                h = -1;
            }
            fprintf(bao, "DONG\n");
            continue;
        }
        if (n > sizeof khung || !doc_du(khung, n)) break;
        if (h < 0) continue;                               /* drop stray frame while channel is closed */
        if (t0 < 0) t0 = bay_gio();
        ngu(t0 + da_phat - bay_gio());
        int gui_duoc = NET_DVR_VoiceComSendData(h, (char *)khung, n);
        if (!gui_duoc || kenh_hong == h) {
            if (!gui_duoc) fprintf(bao, "LOI gửi tiếng hỏng (mã %u)\n", NET_DVR_GetLastError());
            else fprintf(bao, "LOI camera rớt kênh đàm thoại (ngoại lệ 0x%x)\n", EXCEPTION_AUDIOEXCHANGE);
            NET_DVR_StopVoiceCom(h);
            h = -1;                                        /* drop remaining frames of this turn; keep login */
            continue;
        }
        da_phat += aac ? 1024.0 / tan_so : n / 8000.0;
    }
    if (h >= 0) {
        if (t0 >= 0) ngu(t0 + da_phat - bay_gio() + 0.5);
        NET_DVR_StopVoiceCom(h);
    }
    NET_DVR_Logout(uid);
    NET_DVR_Cleanup();
    return 0;
}
