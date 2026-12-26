/* Minimal unistd.h for building asmx with MSVC: io.h plus a POSIX getopt. */
#ifndef ASMX_COMPAT_UNISTD_H
#define ASMX_COMPAT_UNISTD_H

#include <io.h>
#include <stdio.h>
#include <string.h>

static char *optarg;
static int optind = 1, opterr = 1, optopt;

static int getopt(int argc, char *const argv[], const char *optstring)
{
    static int pos = 1;
    const char *arg, *spec;

    if (optind >= argc) return -1;
    arg = argv[optind];
    if (pos == 1) {
        if (arg[0] != '-' || arg[1] == '\0') return -1;
        if (!strcmp(arg, "--")) { optind++; return -1; }
    }
    optopt = (unsigned char)arg[pos];
    spec = strchr(optstring, optopt);
    if (!spec || optopt == ':') {
        if (opterr && optstring[0] != ':') fprintf(stderr, "%s: illegal option -- %c\n", argv[0], optopt);
        if (!arg[++pos]) { optind++; pos = 1; }
        return '?';
    }
    if (spec[1] == ':') {
        if (arg[pos + 1]) {
            optarg = (char *)arg + pos + 1;
        } else if (optind + 1 < argc) {
            optarg = argv[++optind];
        } else {
            optind++;
            pos = 1;
            if (opterr && optstring[0] != ':') fprintf(stderr, "%s: option requires an argument -- %c\n", argv[0], optopt);
            return optstring[0] == ':' ? ':' : '?';
        }
        optind++;
        pos = 1;
    } else {
        optarg = NULL;
        if (!arg[++pos]) { optind++; pos = 1; }
    }
    return optopt;
}

#endif
