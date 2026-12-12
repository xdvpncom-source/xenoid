"""Portable source-PTS reopen regression using extracted production Java.

Synthetic timestamps and PTS only; Android/camera endpoints are not executed.
Run from the Native repository with a JDK available.
"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
REPLAY = ROOT / "tests/camera-runtime-probe/java/org/example/cameraruntimeprobe/ReplayProbeActivity.java"


def block(text, anchor):
    start = text.index(anchor)
    opening = text.index("{", start)
    depth, end = 1, opening + 1
    while depth:
        depth += (text[end] == "{") - (text[end] == "}")
        end += 1
    return text[start:end]


@unittest.skipUnless(shutil.which("javac") and shutil.which("java"), "JDK required")
class CameraReopenPhase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = REPLAY.read_text()
        cls.temporary = tempfile.TemporaryDirectory(prefix="camera-reopen-phase-")
        cls.root = Path(cls.temporary.name)
        extracted = "\n".join(block(cls.source, anchor) for anchor in (
            "static long sourceCycleCount(",
            "static int referenceFrameIndexAtSensorPhase(",
            "private static long sensorPhaseNs(",
            "private static long nextPhaseDeadlineNs(",
            "static final class SourceIndexReopenPlan {",
        ))
        harness = r'''
import java.util.Arrays;
public class ReopenPhaseHarness {
    static final long OLD = 1000000000L, NEW = 8000000000L;
    static final long DURATION = 1000000L;
    static final long[] PTS = {0, 100000, 200000, 500000, 900000};
    static void need(boolean value) { if (!value) throw new AssertionError(); }
    static SourceIndexReopenPlan plan() {
        return new SourceIndexReopenPlan(PTS, DURATION, OLD + 199000000L,
                OLD, NEW, NEW + 250000000L);
    }
    static void refused(Runnable action, int code, SourceIndexReopenPlan p) {
        try { action.run(); throw new AssertionError("invalid acquisition accepted"); }
        catch (IllegalStateException expected) { need(p.failureCode == code && !p.accepted); }
    }
    public static void main(String[] args) {
        if (args[0].equals("margin")) {
            SourceIndexReopenPlan p = plan();
            need(p.targetIndex == 1 && p.targetCycle == 1);
            need(p.captureAtNs == NEW + 1150000000L);
            long oldDeadline = nextPhaseDeadlineNs(NEW, 199000000L,
                    DURATION * 1000L, NEW + 250000000L);
            long latency = 5000000L;
            need(referenceFrameIndexAtSensorPhase(PTS, DURATION,
                    oldDeadline + latency, NEW) == 2);
            p.beforeCapture(p.captureAtNs);
            p.observe(p.captureAtNs + latency, p.captureAtNs + latency + 1L);
            need(p.accepted && p.candidateCount == 1);
        } else if (args[0].equals("wrong-index")) {
            SourceIndexReopenPlan p = plan(); p.beforeCapture(p.captureAtNs);
            refused(() -> p.observe(p.windowEndNs, p.windowEndNs + 1L), 6, p);
            need(p.candidateCount == 1);
        } else if (args[0].equals("missed")) {
            SourceIndexReopenPlan p = plan();
            refused(() -> p.beforeCapture(p.windowEndNs), 2, p);
            need(p.targetCycle == 1 && p.candidateCount == 0);
        } else if (args[0].equals("cycle")) {
            SourceIndexReopenPlan p = plan(); p.beforeCapture(p.captureAtNs);
            long late = p.captureAtNs + p.periodNs;
            refused(() -> p.observe(late, late + 1L), 5, p);
            refused(() -> p.observe(p.captureAtNs, p.captureAtNs + 1L), 7, p);
            need(p.targetCycle == 1 && p.candidateCount == 1);
        } else if (args[0].equals("second-candidate")) {
            SourceIndexReopenPlan p = plan(); p.beforeCapture(p.captureAtNs);
            p.observe(p.captureAtNs, p.captureAtNs + 1L); need(p.accepted);
            try { p.beforeCapture(p.captureAtNs); throw new AssertionError(); }
            catch (IllegalStateException expected) { need(p.failureCode == 7); }
            try { p.observe(p.captureAtNs, p.captureAtNs + 1L); throw new AssertionError(); }
            catch (IllegalStateException expected) { need(p.failureCode == 7 && p.candidateCount == 1); }
        } else if (args[0].equals("variable")) {
            long[] variable = {1000, 3000, 3001, 50000, 900000};
            SourceIndexReopenPlan p = new SourceIndexReopenPlan(variable, DURATION,
                    OLD + 3000500L, OLD, NEW, NEW + 1000000L);
            need(p.targetIndex == 1 && p.targetCycle == 0);
            need(p.windowEndNs - p.windowStartNs == 1000L);
            need(p.captureAtNs == NEW + 3000500L);
            p.beforeCapture(p.captureAtNs); p.observe(p.captureAtNs, p.captureAtNs + 1L);
            need(p.accepted);
        } else if (args[0].equals("wrap")) {
            SourceIndexReopenPlan p = new SourceIndexReopenPlan(PTS, DURATION,
                    OLD + 950000000L, OLD, NEW, NEW + 975000000L);
            need(p.targetIndex == 4 && p.targetCycle == 1);
            need(p.captureAtNs == NEW + 1950000000L);
            p.beforeCapture(p.captureAtNs); p.observe(p.captureAtNs, p.captureAtNs + 1L);
            need(p.accepted);
        } else if (args[0].equals("invalid")) {
            try { new SourceIndexReopenPlan(new long[]{0, 5, 5}, 10,
                    OLD + 1L, OLD, NEW, NEW + 1L); throw new AssertionError(); }
            catch (IllegalArgumentException expected) { }
            try { new SourceIndexReopenPlan(PTS, DURATION,
                    OLD - 1L, OLD, NEW, NEW + 1L); throw new AssertionError(); }
            catch (IllegalArgumentException expected) { }
        } else throw new AssertionError("unknown test case");
        System.out.println(args[0] + ":PASS");
    }
'''
        java = cls.root / "ReopenPhaseHarness.java"
        java.write_text(harness + extracted + "\n}\n")
        subprocess.run(["javac", "-d", str(cls.root), str(java)],
                       check=True, capture_output=True, timeout=30)

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_exact_source_pts_planner_with_synthetic_epochs(self):
        for mode in ("margin", "wrong-index", "missed", "cycle",
                     "second-candidate", "variable", "wrap", "invalid"):
            with self.subTest(mode=mode):
                result = subprocess.run(["java", "-cp", str(self.root),
                                         "ReopenPhaseHarness", mode],
                                        check=True, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.stderr, "")
                self.assertEqual(result.stdout.strip(), mode + ":PASS")

    def test_thresholds_one_candidate_and_no_pixel_selection(self):
        for name, value in (("CONTENT_DELTA_LIMIT", "36.0"),
                            ("NATURALIZED_PAIR_DELTA_LIMIT", "12.0"),
                            ("FAITHFUL_PAIR_DELTA_LIMIT", "6.0")):
            self.assertIn("private static final double " + name + " = " + value + ";", self.source)
        planner = block(self.source, "static final class SourceIndexReopenPlan {")
        reopened = block(self.source, "private CameraSupport.Frame[] captureReopened(")
        self.assertEqual(reopened.count("captureFrame("), 2)  # Warmup + one candidate.
        for text in (planner, reopened):
            self.assertNotIn(".sample", text)
            self.assertNotIn("meanDelta", text)
        self.assertNotIn("for (", reopened)
        self.assertNotIn("while (", reopened)
        self.assertIn("plan.beforeCapture(", reopened)
        self.assertIn("plan.observe(frame.timestamp,", reopened)
        self.assertIn("&& report.getBoolean(\"reopenMatched\")", self.source)


if __name__ == "__main__":
    unittest.main()
