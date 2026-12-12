#!/usr/bin/env python3
"""Exercise the production parser/gesture code with a deterministic event sink.

No input device, Android runtime, or root access is used. Linux-only setup code is
excluded so the same gesture code can be checked on the macOS build host.
"""
import json
import hashlib
import os
import sys
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest

D = Path(__file__).resolve().parent
ROOT = D.parents[1]
import importlib.util
_spec=importlib.util.spec_from_file_location('optional_input_source',D/'prepare.py')
builder=importlib.util.module_from_spec(_spec);_spec.loader.exec_module(builder)
SOURCE=Path(os.environ.get('XENOID_INPUT_TEST_SOURCE',str(ROOT/'native/xenoid-input/xenoid_input.c'))).resolve()


def function(source, name):
    start = source.index("static ", source.index(name + "(") - 40)
    brace = source.index("{", source.index(name + "(", start))
    depth = 1
    end = brace + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


PREFIX = r'''
#define _GNU_SOURCE
#include <errno.h>
#include <limits.h>
#include <stdint.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>
#define TIMER_ABSTIME 1
#define MAX_GESTURE_DURATION_MS 15000
enum { EV_SYN=0, EV_KEY=1, EV_ABS=3, SYN_REPORT=0, ABS_X=0, ABS_Y=1,
 ABS_PRESSURE=24, ABS_MT_SLOT=47, ABS_MT_TOUCH_MAJOR=48, ABS_MT_TOUCH_MINOR=49,
 ABS_MT_WIDTH_MAJOR=50, ABS_MT_WIDTH_MINOR=51, ABS_MT_ORIENTATION=52,
 ABS_MT_POSITION_X=53, ABS_MT_POSITION_Y=54, ABS_MT_TRACKING_ID=57,
 ABS_MT_PRESSURE=58, BTN_TOOL_FINGER=325, BTN_TOUCH=330 };
struct { int x_min,x_max,y_min,y_max,pressure_max,tracking_min,tracking_max; }
 g_profile={0,1000,0,1000,255,0,31};
static volatile sig_atomic_t g_stop_service;
static int g_emit_failed, event_count, sleeps, fail_at=-1;
static uint64_t now_ns=1000000000, deadlines[2000];
static int events[200000][4];
static const char *scenario;
static int emit_event(int fd, int type, int code, int value) {
 (void)fd;
 if(event_count>=200000) abort();
 int failed=event_count==fail_at;
 events[event_count][0]=type; events[event_count][1]=code;
 events[event_count][2]=value; events[event_count++][3]=!failed;
 if(failed) { g_emit_failed=1; return -1; } return 0;
}
static uint64_t monotonic_ns(void) { return now_ns; }
static int fake_sleep(clockid_t clock, int flags, const struct timespec *t, struct timespec *r) {
 (void)clock;(void)flags;(void)r;
 uint64_t deadline=(uint64_t)t->tv_sec*1000000000+(uint64_t)t->tv_nsec;
 deadlines[sleeps++]=deadline;
 if(!strcmp(scenario,"cancel")) { g_stop_service=1; return EINTR; }
 if(!strcmp(scenario,"eintr") && sleeps==1) return EINTR;
 if(!strcmp(scenario,"sleep_error")) return EIO;
 now_ns=deadline+(!strcmp(scenario,"late") ? 20000000000ULL : 0);
 if(!strcmp(scenario,"partial_late") && sleeps==1)now_ns+=25000000;
 return 0;
}
static ssize_t fake_recv(int fd, void *b, size_t n, int flags) {
 (void)fd;(void)b;(void)n;(void)flags;
 if(!strcmp(scenario,"disconnect") && sleeps) return 0;
 errno=ENOTSOCK;return -1;
}
#define clock_nanosleep fake_sleep
#define recv fake_recv
static int status(FILE *out) { fputs("{\"ok\":true,\"kind\":\"status\"}\n",out);return 0; }
static int reload_input_device(int *fd,FILE *out) {(void)fd;return status(out);}
static int tap(int fd,FILE *out,int x,int y) {(void)fd;fprintf(out,"{\"ok\":true,\"tap\":[%d,%d]}\n",x,y);return 0;}
static int swipe(int fd,FILE *out,int a,int b,int c,int d,int ms) {
 (void)fd;fprintf(out,"{\"ok\":true,\"swipe\":[%d,%d,%d,%d,%d]}\n",a,b,c,d,ms);return 0;
}
'''

MAIN = r'''
int main(int argc,char **argv) {
 if(argc!=3)return 99;
 scenario=argv[1];if(!strcmp(scenario,"write_error"))fail_at=5;
 if(!strcmp(scenario,"stop"))g_stop_service=1;
 if(!strcmp(scenario,"narrow_ids"))g_profile.tracking_max=1;
 FILE *out=tmpfile();FILE *input=tmpfile();if(!out||!input)return 98;
 size_t n=strlen(argv[2]);fwrite(argv[2],1,n,input);
 if(!strcmp(scenario,"embedded_nul")) { fputc(0,input);fputs("junk",input); }
 if(strcmp(scenario,"unterminated"))fputc('\n',input);
 rewind(input);char line[MAX_COMMAND_BYTES];int fd=1;
 int result=read_command(input,line,sizeof(line));
 if(result==0)result=handle_command(&fd,out,line);
 else {result=64;fputs("{\"ok\":false,\"error\":\"packet\"}\n",out);}
 rewind(out);char response[1024];if(!fgets(response,sizeof(response),out))return 97;
 response[strcspn(response,"\n")]=0;
 printf("{\"result\":%d,\"response\":%s,\"events\":[",result,response);
 for(int i=0;i<event_count;i++)printf("%s[%d,%d,%d,%d]",i?",":"",events[i][0],events[i][1],events[i][2],events[i][3]);
 printf("],\"deadlines\":[");for(int i=0;i<sleeps;i++)printf("%s%llu",i?",":"",(unsigned long long)deadlines[i]);
 printf("]}\n");fclose(input);fclose(out);return 0;
}
'''


def command(n=2, duration=20):
    return " ".join(["multiswipe", str(n), str(duration)] +
                    [str(v) for i in range(n) for v in (i, 10+i, 20+i, 100+i, 200+i)])


class Multitouch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cc = shutil.which("cc")
        if not cc:
            raise unittest.SkipTest("C compiler unavailable")
        cls.temp = tempfile.TemporaryDirectory()
        source = builder.prepare_source(SOURCE, Path(cls.temp.name).resolve() / "patched-source").read_text()
        gesture = source[source.index("/* Multi-contact commands"):source.index("static int run_service(void)")]
        helpers = "\n".join(function(source, name) for name in
                            ("clamp_int", "valid_point", "pressure_percent", "sync_frame", "parse_int_arg"))
        harness = Path(cls.temp.name) / "harness.c"
        harness.write_text(PREFIX + helpers + gesture + MAIN)
        cls.binary = Path(cls.temp.name) / "harness"
        subprocess.run([cc, "-std=c11", "-Wall", "-Wextra", "-Werror", "-O1", "-g",
                        "-fsanitize=address,undefined", str(harness), "-o", str(cls.binary)],
                       check=True, capture_output=True, text=True)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def run_command(self, cmd, scenario="normal"):
        p = subprocess.run([str(self.binary), scenario, cmd], capture_output=True, text=True, check=True)
        self.assertNotIn("runtime error", p.stderr)
        self.assertNotIn("AddressSanitizer", p.stderr)
        return json.loads(p.stdout)

    def test_original_client_forwards_multiswipe_to_patched_service(self):
        # Compile the actual unchanged client and main dispatch, using only a
        # temporary Unix socket and the patched service's deterministic sink.
        base=SOURCE.read_text()
        with tempfile.TemporaryDirectory(prefix="xi-",dir="/tmp") as directory:
            root=Path(directory);path=str(root/"socket");binary=root/"old-client"
            prefix='#include <stdio.h>\n#include <string.h>\n#include <unistd.h>\n#include <sys/socket.h>\n#include <sys/un.h>\n#ifndef SOCK_CLOEXEC\n#define SOCK_CLOEXEC 0\n#endif\n'
            source=prefix+'#define INPUT_SOCKET_PATH '+json.dumps(path)+'\n'
            source+='static int run_service(void) { return 98; }\n'+function(base,"run_client")+'\n'
            source+=base[base.index('int main(int argc, char **argv) {'):]
            cfile=root/'client.c';cfile.write_text(source)
            subprocess.run([shutil.which('cc'),'-std=c11','-Wall','-Wextra','-Werror',str(cfile),'-o',str(binary)],check=True,capture_output=True)
            for cmd in (command(), 'tap 12 34', 'swipe 1 2 3 4 20', 'status'):
                with self.subTest(command=cmd.split()[0]),socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as server:
                    server.bind(path);server.listen(1);server.settimeout(3)
                    received=[];errors=[]
                    def respond():
                        try:
                            connection,_=server.accept()
                            with connection,connection.makefile('rb') as stream:
                                request=stream.readline(4096).decode();received.append(request)
                                response=self.run_command(request.strip())['response']
                                connection.sendall((json.dumps(response,separators=(',',':'))+'\n').encode())
                        except BaseException as error:errors.append(error)
                    thread=threading.Thread(target=respond);thread.start()
                    try:
                        result=subprocess.run([str(binary),*cmd.split()],capture_output=True,text=True,timeout=5)
                    finally:thread.join(timeout=5)
                    self.assertFalse(thread.is_alive());self.assertEqual(errors,[])
                    self.assertEqual(received,[cmd+'\n']);self.assertEqual(result.returncode,0)
                    self.assertTrue(json.loads(result.stdout)['ok'])
                Path(path).unlink()

    def test_disconnect_detection_uses_real_socket_eof(self):
        # Compile the actual production cancellation predicate with real recv:
        # an idle live peer is not cancelled; its EOF and SIGTERM flag are.
        source = (Path(self.temp.name) / "patched-source/xenoid_input.c").read_text()
        prefix = ('#define _GNU_SOURCE\n#include <assert.h>\n#include <errno.h>\n'
                  '#include <signal.h>\n#include <stdio.h>\n#include <sys/socket.h>\n'
                  '#include <unistd.h>\nstatic volatile sig_atomic_t g_stop_service;\n')
        main = '''
int main(void) {
 int pair[2]; assert(socketpair(AF_UNIX, SOCK_STREAM, 0, pair) == 0);
 FILE *out = fdopen(pair[0], "r+"); assert(out);
 assert(multi_cancel_requested(out) == 0);
 close(pair[1]); assert(multi_cancel_requested(out) == 1);
 fclose(out);
 assert(socketpair(AF_UNIX, SOCK_STREAM, 0, pair) == 0);
 out = fdopen(pair[0], "r+"); assert(out); g_stop_service = 1;
 assert(multi_cancel_requested(out) == 1);
 fclose(out); close(pair[1]); return 0;
}
'''
        root = Path(self.temp.name)
        cfile, binary = root/'socket-eof.c', root/'socket-eof'
        cfile.write_text(prefix + function(source, 'multi_cancel_requested') + main)
        subprocess.run([shutil.which('cc'), '-std=c11', '-Wall', '-Wextra', '-Werror',
                        '-fsanitize=address,undefined', str(cfile), '-o', str(binary)],
                       check=True, capture_output=True, timeout=30)
        result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertEqual(result.stderr, '')

    def frames(self, result):
        frames, current = [], []
        for event in result["events"]:
            current.append(event)
            if event[:3] == [0, 0, 0]:
                frames.append(current)
                current = []
        self.assertFalse(current)
        return frames

    def assert_released(self, result, n):
        last = self.frames(result)[-1]
        slot = None
        released = []
        for ev, code, value, _ in last:
            if (ev, code) == (3, 47): slot = value
            if (ev, code, value) == (3, 57, -1): released.append(slot)
            if (ev, code) == (1, 330): self.assertEqual(len(released), n)
        self.assertEqual(released, list(range(n)))
        self.assertIn([1, 330, 0, 1], last)
        self.assertIn([1, 325, 0, 1], last)

    def test_two_five_and_ten_independent_contacts(self):
        for n in (2, 5, 10):
            r = self.run_command(command(n))
            self.assertEqual(r["result"], 0)
            frames = self.frames(r)
            self.assertEqual(frames[0][:2], [[1,330,1,1],[1,325,1,1]])
            active = {}
            for frame_i, frame in enumerate(frames[:-1]):
                slot = None
                legacy = []
                for ev, code, value, accepted in frame:
                    self.assertTrue(accepted)
                    if (ev, code) == (3, 47): slot = value
                    if (ev, code) == (3, 57): active[slot] = value
                    if ev == 3 and code in (0, 1, 24): legacy.append(slot)
                self.assertEqual(active, dict(enumerate(range(n))))
                self.assertEqual(legacy, [0, 0, 0])
                for slot in range(n):
                    start = frame.index([3, 47, slot, 1])
                    tail = frame[start:]
                    x = next(e[2] for e in tail if e[:2] == [3, 53])
                    y = next(e[2] for e in tail if e[:2] == [3, 54])
                    self.assertEqual(x, 10+slot + (90*frame_i)//2)
                    self.assertEqual(y, 20+slot + (180*frame_i)//2)
            self.assert_released(r, n)
            self.assertEqual(r["deadlines"], [1010000000, 1020000000])

    def test_invalid_packet_emits_nothing(self):
        malformed = ["", "multiswipe", command(1), command(11), command(2, 15), command(2, 15001),
                     command()+" 0", command().replace("20 0", "20 nope", 1),
                     "multiswipe 2 20 0 -1 20 100 200 1 11 21 101 201",
                     "multiswipe 2 20 0 10 20 100 200 0 11 21 101 201",
                     "multiswipe 2 20 0 10 20 100 200 32 11 21 101 201",
                     "multiswipe 2 20 0 10 20 100 200 1 11 21 2147483648 201",
                     " ".join(["status"]*54), "x"*1024]
        for cmd in malformed:
            with self.subTest(cmd=cmd[:80]):
                r=self.run_command(cmd)
                self.assertEqual(r["result"],64)
                self.assertEqual(r["events"],[])
        for scenario in ("unterminated", "embedded_nul", "narrow_ids"):
            r=self.run_command(command(3),scenario)
            self.assertEqual(r["result"],64)
            self.assertEqual(r["events"],[])

    def test_interruption_disconnect_and_failed_write_release(self):
        for scenario in ("cancel", "disconnect", "write_error", "sleep_error"):
            with self.subTest(scenario=scenario):
                r=self.run_command(command(10),scenario)
                self.assertNotEqual(r["result"],0)
                self.assertFalse(r["response"]["ok"])
                self.assert_released(r,10)
                self.assertEqual(len(self.frames(r)),2)
        r=self.run_command(command(),"stop")
        self.assertEqual(r["events"],[])
        self.assertEqual(r["result"],4)

    def test_late_wakeup_skips_stale_frames_and_eintr_retries(self):
        r=self.run_command(command(2,100),"late")
        self.assertEqual(len(self.frames(r)),3)
        self.assert_released(r,2)
        self.assertEqual(r["result"],0)
        r=self.run_command(command(),"eintr")
        self.assertEqual(r["result"],0)
        self.assertEqual(r["deadlines"],[1010000000,1010000000,1020000000])
        r=self.run_command(command(2,100),"partial_late")
        self.assertEqual(len(self.frames(r)),10)
        self.assertEqual(r["deadlines"][:2],[1010000000,1040000000])

    def test_idempotent_cancel_and_old_command_routing(self):
        r=self.run_command("cancel")
        self.assertEqual(r["result"],0)
        self.assert_released(r,10)
        self.assertEqual(self.run_command("tap 12 34")["response"]["tap"],[12,34])
        self.assertEqual(self.run_command("swipe 1 2 3 4 20")["response"]["swipe"],[1,2,3,4,20])
        self.assertEqual(self.run_command("status")["response"]["kind"],"status")


class OptionalSource(unittest.TestCase):
    def test_exact_reconstruction_preserves_canonical_and_legacy_functions(self):
        original = SOURCE.read_bytes()
        with tempfile.TemporaryDirectory() as td:
            target = builder.prepare_source(SOURCE, Path(td).resolve()/'private-source')
            patched = target.read_bytes()
            self.assertEqual(hashlib.sha256(patched).hexdigest(), builder.PATCHED_SHA256)
            for name in ('profile_json_path', 'load_profile', 'create_device', 'run_client',
                         'tap', 'swipe', 'status'):
                self.assertEqual(function(original.decode(), name), function(patched.decode(), name))
            self.assertIn('#define INPUT_SOCKET_PATH "/dev/socket/.inputd"', patched.decode())
            self.assertFalse(target.is_symlink())
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(SOURCE.read_bytes(), original)

    def test_modified_base_and_public_output_refuse_without_replacement(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve();changed = root/'changed.c';changed.write_bytes(b'changed')
            output = root/'unused'
            with self.assertRaisesRegex(RuntimeError, 'base_source_changed'):
                builder.prepare_source(changed, output)
            self.assertFalse(output.exists())
        forbidden = SOURCE.parents[2]/'forbidden-input-test-output'
        self.assertFalse(forbidden.exists())
        with self.assertRaisesRegex(RuntimeError, 'private_output_required'):
            builder.prepare_source(SOURCE, forbidden)
        self.assertFalse(forbidden.exists())


if __name__ == '__main__':
    unittest.main()
