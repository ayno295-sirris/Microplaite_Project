/* Temporary read-only inspection for the Raspberry Pi CPython 3.13 build.
 * The only target data printed are frame names and selected Microplaite fields.
 * Build against the target interpreter's matching development headers.
 */
#define _GNU_SOURCE
#define Py_BUILD_CORE
#include <Python.h>
#include "internal/pycore_dict.h"
#include "internal/pycore_frame.h"
#include "internal/pycore_long.h"
#include "internal/pycore_runtime.h"

#include <fcntl.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <structmember.h>
#include <unistd.h>

static int memfd;

static bool read_at(uintptr_t address, void *out, size_t size)
{
    return address && pread(memfd, out, size, (off_t)address) == (ssize_t)size;
}

static uintptr_t pointer_at(uintptr_t address)
{
    uintptr_t value = 0;
    return read_at(address, &value, sizeof(value)) ? value : 0;
}

static bool type_name(uintptr_t object, char name[96])
{
    uintptr_t type = pointer_at(object + offsetof(PyObject, ob_type));
    uintptr_t chars = type ? pointer_at(type + offsetof(PyTypeObject, tp_name)) : 0;
    if (!read_at(chars, name, 95))
        return false;
    name[95] = '\0';
    return true;
}

static bool string_at(uintptr_t address, char *out, size_t size)
{
    PyASCIIObject text;
    char name[96];
    if (!type_name(address, name) || strcmp(name, "str") ||
        !read_at(address, &text, sizeof(text)) || !text.state.compact ||
        text.state.kind != 1 || text.length < 0 || (size_t)text.length >= size)
        return false;
    uintptr_t data = address + (text.state.ascii ? sizeof(text) : sizeof(PyCompactUnicodeObject));
    if (text.length && !read_at(data, out, text.length))
        return false;
    out[text.length] = '\0';
    return true;
}

static uintptr_t lookup(uintptr_t keys, uintptr_t values, const char *name)
{
    PyDictKeysObject header;
    if (!read_at(keys, &header, sizeof(header)) || header.dk_log2_index_bytes > 16 ||
        header.dk_nentries < 0 || header.dk_nentries > 4096)
        return 0;
    uintptr_t offset = keys + offsetof(PyDictKeysObject, dk_indices) +
                       (1UL << header.dk_log2_index_bytes);
    for (Py_ssize_t index = 0; index < header.dk_nentries; index++) {
        uintptr_t key, value;
        if (header.dk_kind == DICT_KEYS_GENERAL) {
            PyDictKeyEntry entry;
            if (!read_at(offset + index * sizeof(entry), &entry, sizeof(entry)))
                break;
            key = (uintptr_t)entry.me_key;
            value = (uintptr_t)entry.me_value;
        } else {
            PyDictUnicodeEntry entry;
            if (!read_at(offset + index * sizeof(entry), &entry, sizeof(entry)))
                break;
            key = (uintptr_t)entry.me_key;
            value = (uintptr_t)entry.me_value;
        }
        char text[96];
        if (string_at(key, text, sizeof(text)) && !strcmp(text, name))
            return values ? pointer_at(values + offsetof(PyDictValues, values) +
                                       index * sizeof(uintptr_t)) : value;
    }
    return 0;
}

static uintptr_t dict_item(uintptr_t address, const char *name)
{
    PyDictObject dict;
    return read_at(address, &dict, sizeof(dict))
               ? lookup((uintptr_t)dict.ma_keys, (uintptr_t)dict.ma_values, name) : 0;
}

static uintptr_t field(uintptr_t object, const char *name)
{
    uintptr_t type = pointer_at(object + offsetof(PyObject, ob_type));
    PyTypeObject layout;
    if (!read_at(type, &layout, sizeof(layout)))
        return 0;
    if (layout.tp_flags & Py_TPFLAGS_MANAGED_DICT) {
        uintptr_t dict = pointer_at(object + MANAGED_DICT_OFFSET);
        if (dict)
            return dict_item(dict, name);
        if (layout.tp_flags & Py_TPFLAGS_INLINE_VALUES) {
            uintptr_t keys = pointer_at(type + offsetof(PyHeapTypeObject, ht_cached_keys));
            return lookup(keys, object + sizeof(PyObject), name);
        }
    } else if (layout.tp_dictoffset > 0) {
        uintptr_t value = dict_item(pointer_at(object + layout.tp_dictoffset), name);
        if (value)
            return value;
    }
    uintptr_t descriptor = dict_item((uintptr_t)layout.tp_dict, name);
    char kind[96];
    if (type_name(descriptor, kind) && !strcmp(kind, "member_descriptor")) {
        uintptr_t address = pointer_at(descriptor + offsetof(PyMemberDescrObject, d_member));
        PyMemberDef member;
        if (read_at(address, &member, sizeof(member)) && member.type == Py_T_OBJECT_EX &&
            member.offset > 0 && member.offset < layout.tp_basicsize)
            return pointer_at(object + member.offset);
    }
    return 0;
}

static void show(const char *label, uintptr_t object)
{
    char kind[96], value[512];
    printf("%s = ", label);
    if (string_at(object, value, sizeof(value))) {
        printf("%s\n", value);
    } else if (type_name(object, kind)) {
        PyLongObject integer;
        if ((!strcmp(kind, "int") || !strcmp(kind, "bool")) &&
            read_at(object, &integer, sizeof(integer)) &&
            integer.long_value.lv_tag < (2 << _PyLong_NON_SIZE_BITS)) {
            Py_ssize_t sign = 1 - (Py_ssize_t)(integer.long_value.lv_tag & _PyLong_SIGN_MASK);
            printf("%zd\n", sign * (Py_ssize_t)integer.long_value.ob_digit[0]);
        } else {
            printf("<%s>\n", kind);
        }
    } else {
        puts("<unavailable>");
    }
}

static uintptr_t local(uintptr_t frame, uintptr_t code, const char *name)
{
    uintptr_t names = pointer_at(code + offsetof(PyCodeObject, co_localsplusnames));
    Py_ssize_t count;
    if (!read_at(names + offsetof(PyVarObject, ob_size), &count, sizeof(count)) ||
        count < 0 || count > 128)
        return 0;
    for (Py_ssize_t i = 0; i < count; i++) {
        char label[96];
        uintptr_t key = pointer_at(names + offsetof(PyTupleObject, ob_item) + i * sizeof(uintptr_t));
        if (string_at(key, label, sizeof(label)) && !strcmp(label, name))
            return pointer_at(frame + offsetof(_PyInterpreterFrame, localsplus) + i * sizeof(uintptr_t));
    }
    return 0;
}

/* CPython 3.13 Modules/_collectionsmodule.c, first members of deque and block. */
struct deque_head {
    PyObject_VAR_HEAD
    uintptr_t leftblock, rightblock;
    Py_ssize_t leftindex, rightindex;
};

struct deque_block {
    uintptr_t leftlink, values[64], rightlink;
};

static void show_camera_and_link_logs(uintptr_t object)
{
    char kind[96], entry[512];
    struct deque_head head;
    if (!type_name(object, kind) || strcmp(kind, "collections.deque") ||
        !read_at(object, &head, sizeof(head)) || head.ob_base.ob_size < 0 ||
        head.ob_base.ob_size > 50 || head.leftindex < 0 || head.leftindex >= 64)
        return;
    uintptr_t block_address = head.leftblock;
    Py_ssize_t index = head.leftindex;
    for (Py_ssize_t remaining = head.ob_base.ob_size; remaining > 0;) {
        struct deque_block block;
        if (!read_at(block_address, &block, sizeof(block)))
            break;
        for (; remaining > 0 && index < 64; index++, remaining--) {
            if (string_at(block.values[index], entry, sizeof(entry)) &&
                (strcasestr(entry, "camera") || strcasestr(entry, "video") ||
                 strcasestr(entry, "timelapse") || strcasestr(entry, "logging") ||
                 strcasestr(entry, "lost") || strcasestr(entry, "timeout") ||
                 strcasestr(entry, "timed out") || strcasestr(entry, "esp32") ||
                 strcasestr(entry, "heartbeat") || strcasestr(entry, "transport")))
                printf("controller.log = %s\n", entry);
        }
        block_address = block.rightlink;
        index = 0;
    }
}

static void app_state(uintptr_t frame, uintptr_t code)
{
    uintptr_t controller = local(frame, code, "controller");
    uintptr_t client = local(frame, code, "selected_client");
    uintptr_t window = local(frame, code, "window");
    uintptr_t state = field(controller, "state");
    uintptr_t session = field(client, "session");
    uintptr_t request_client = field(session, "client");
    show("window._camera_mode", field(window, "_camera_mode"));
    show("window._camera_backend", field(window, "_camera_backend"));
    show("window._video_recorder", field(window, "_video_recorder"));
    show("window._camera", field(window, "_camera"));
    show("V2Session._state", field(field(session, "_state"), "_value_"));
    show("V2Session._heartbeat_thread", field(session, "_heartbeat_thread"));
    show("V2Client._next_request_id", field(request_client, "_next_request_id"));
    show("V2UiClient._poll_thread", field(client, "_poll_thread"));
    uintptr_t error = field(client, "_poll_error");
    show("V2UiClient._poll_error", error);
    char kind[96];
    if (type_name(error, kind) && strstr(kind, "Error")) {
        uintptr_t args = pointer_at(error + offsetof(PyBaseExceptionObject, args));
        show("V2UiClient._poll_error.args[0]", pointer_at(args + offsetof(PyTupleObject, ob_item)));
    }
    show("AppState.connected", field(state, "connected"));
    show("AppState.last_message", field(state, "last_message"));
    show("AppState.comm_state", field(state, "comm_state"));
    show("AppState.heartbeat_age_ms", field(state, "heartbeat_age_ms"));
    show("AppState.session_state", field(state, "session_state"));
    show("ThermalState.mode (cached)", field(field(state, "thermal"), "mode"));
    show_camera_and_link_logs(field(controller, "logs"));
}

int main(int argc, char **argv)
{
    bool frames_only = argc == 4 && !strcmp(argv[3], "--frames-only");
    if ((argc != 3 && !frames_only) || strspn(argv[1], "0123456789") != strlen(argv[1])) {
        fprintf(stderr, "usage: %s MICROPLAITE_PID PYRUNTIME_HEX_ADDRESS [--frames-only]\n", argv[0]);
        return 2;
    }
    char path[128], command[4096] = {0};
    snprintf(path, sizeof(path), "/proc/%s/cmdline", argv[1]);
    int cmdfd = open(path, O_RDONLY | O_CLOEXEC);
    ssize_t length = cmdfd < 0 ? -1 : read(cmdfd, command, sizeof(command) - 1);
    if (cmdfd >= 0)
        close(cmdfd);
    for (ssize_t i = 0; i < length; i++)
        if (!command[i])
            command[i] = ' ';
    if (length <= 0 || !strstr(command, "/scripts/run_microplaite_ui.py")) {
        fputs("Target is not the Microplaite launcher process.\n", stderr);
        return 2;
    }
    snprintf(path, sizeof(path), "/proc/%s/mem", argv[1]);
    memfd = open(path, O_RDONLY | O_CLOEXEC);
    if (memfd < 0) {
        perror(path);
        return 2;
    }
    uintptr_t runtime = strtoull(argv[2], NULL, 16);
    uintptr_t interp = pointer_at(runtime + offsetof(_PyRuntimeState, interpreters.main));
    uintptr_t thread = pointer_at(interp + offsetof(PyInterpreterState, threads.head));
    bool found = false;
    for (int i = 0; thread && i < 32; i++) {
        PyThreadState state;
        if (!read_at(thread, &state, sizeof(state)))
            break;
        printf("Python TID %lu\n", state.native_thread_id);
        uintptr_t frame = (uintptr_t)state.current_frame;
        for (int j = 0; frame && j < 32; j++) {
            _PyInterpreterFrame current;
            if (!read_at(frame, &current, sizeof(current)))
                break;
            uintptr_t code = (uintptr_t)current.f_executable;
            char kind[96], name[96];
            if (type_name(code, kind) && !strcmp(kind, "code") &&
                string_at(pointer_at(code + offsetof(PyCodeObject, co_name)), name, sizeof(name))) {
                printf("  %s\n", name);
                if (!strcmp(name, "run_gui")) {
                    if (!frames_only)
                        app_state(frame, code);
                    found = true;
                }
            }
            frame = (uintptr_t)current.previous;
        }
        thread = (uintptr_t)state.next;
    }
    close(memfd);
    return found ? 0 : 1;
}
