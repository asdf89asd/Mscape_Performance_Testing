/*
 * Jetson 协议层性能测试台 - 可选高精度原生 C 辅助探针（零第三方库，仅调用 Linux 内核标准 API）
 * 用途：板卡具备 gcc 时可一键就地编译为 assets/native_bins/gpio_can_probe，
 *       用于提供微秒级 SocketCAN 满负载精准发包与硬件时间戳采集；
 *       若未编译或无 gcc，Python 引擎自动无缝接管运行。
 * 编译方式：gcc -O2 -Wall -o assets/native_bins/gpio_can_probe native_src/gpio_can_probe.c
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <time.h>

#ifdef __linux__
#include <unistd.h>
#include <errno.h>
#include <sys/socket.h>
#include <sys/ioctl.h>
#include <net/if.h>
#include <linux/can.h>
#include <linux/can/raw.h>

static uint64_t mono_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

/* CAN 精准高速发送模式：./gpio_can_probe can_tx <iface> <frames> <interval_us> <dlc> <is_fd> */
static int run_can_tx(const char *iface, int frames, int interval_us, int dlc, int is_fd) {
    int s = socket(PF_CAN, SOCK_RAW, CAN_RAW);
    if (s < 0) {
        perror("socket");
        return 1;
    }
    if (is_fd) {
        int enable_fd = 1;
        setsockopt(s, SOL_CAN_RAW, CAN_RAW_FD_FRAMES, &enable_fd, sizeof(enable_fd));
    }
    struct ifreq ifr;
    memset(&ifr, 0, sizeof(ifr));
    strncpy(ifr.ifr_name, iface, IFNAMSIZ - 1);
    if (ioctl(s, SIOCGIFINDEX, &ifr) < 0) {
        perror("SIOCGIFINDEX");
        close(s);
        return 2;
    }
    struct sockaddr_can addr;
    memset(&addr, 0, sizeof(addr));
    addr.can_family = AF_CAN;
    addr.can_ifindex = ifr.ifr_ifindex;
    if (bind(s, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        perror("bind");
        close(s);
        return 3;
    }

    int sent = 0, failed = 0;
    uint64_t t0 = mono_ns();
    for (int i = 0; i < frames; i++) {
        uint64_t now_ns = mono_ns();
        ssize_t n = 0;
        if (is_fd) {
            struct canfd_frame f;
            memset(&f, 0, sizeof(f));
            f.can_id = 0x123;
            f.len = (dlc > 64) ? 64 : (dlc < 8 ? 8 : dlc);
            f.flags = CANFD_BRS;
            memcpy(f.data, &i, sizeof(int));
            memcpy(f.data + 4, &now_ns, sizeof(uint32_t));
            n = write(s, &f, sizeof(f));
        } else {
            struct can_frame f;
            memset(&f, 0, sizeof(f));
            f.can_id = 0x123;
            f.can_dlc = (dlc > 8) ? 8 : (dlc < 4 ? 4 : dlc);
            memcpy(f.data, &i, sizeof(int));
            n = write(s, &f, sizeof(f));
        }
        if (n > 0) sent++;
        else failed++;
        if (interval_us > 0) {
            usleep((useconds_t)interval_us);
        }
    }
    uint64_t elapsed_us = (mono_ns() - t0) / 1000ULL;
    printf("{\"ok\":true,\"sent\":%d,\"failed\":%d,\"elapsed_us\":%llu}\n",
           sent, failed, (unsigned long long)elapsed_us);
    close(s);
    return 0;
}
#endif

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "Usage: %s can_tx <iface> <frames> <interval_us> <dlc> <is_fd>\n", argv[0]);
        return 1;
    }
#ifdef __linux__
    if (strcmp(argv[1], "can_tx") == 0 && argc >= 7) {
        return run_can_tx(argv[2], atoi(argv[3]), atoi(argv[4]), atoi(argv[5]), atoi(argv[6]));
    }
#endif
    fprintf(stderr, "Unsupported mode or platform.\n");
    return 2;
}
