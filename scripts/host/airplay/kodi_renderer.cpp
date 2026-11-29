// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (c) 2026 alex-mextner
#include "kodi_renderer.h"
#include <cerrno>
#include <cstring>
#include <mutex>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

namespace {
std::mutex transport_lock;
int transport_fd = -1;

bool private_socket(const char *path) {
    struct stat info {};
    if (lstat(path, &info) != 0 || !S_ISSOCK(info.st_mode)) return false;
    return info.st_uid == getuid() && (info.st_mode & 0077) == 0;
}

void close_transport() {
    if (transport_fd >= 0) {
        shutdown(transport_fd, SHUT_RDWR);
        close(transport_fd);
        transport_fd = -1;
    }
}
}

int kodi_renderer_init(const char *socket_path) {
    std::lock_guard<std::mutex> guard(transport_lock);
    close_transport();
    sockaddr_un address {};
    address.sun_family = AF_UNIX;
    if (!socket_path || strlen(socket_path) >= sizeof(address.sun_path)) return -1;
    if (!private_socket(socket_path)) return -1;
    memcpy(address.sun_path, socket_path, strlen(socket_path) + 1);
    const int fd = socket(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;
    if (connect(fd, reinterpret_cast<sockaddr *>(&address), sizeof(address)) != 0) {
        close(fd);
        return -1;
    }
    ucred peer {};
    socklen_t peer_size = sizeof(peer);
    if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &peer, &peer_size) != 0
            || peer.uid != getuid()) {
        close(fd);
        return -1;
    }
    transport_fd = fd;
    const char hello[] = "J{\"event\":\"idle\",\"protocol\":1}";
    if (send(fd, hello, sizeof(hello) - 1, MSG_NOSIGNAL | MSG_DONTWAIT)
            != static_cast<ssize_t>(sizeof(hello) - 1)) {
        close_transport();
        return -1;
    }
    return 0;
}

void kodi_renderer_destroy() {
    std::lock_guard<std::mutex> guard(transport_lock);
    close_transport();
}
