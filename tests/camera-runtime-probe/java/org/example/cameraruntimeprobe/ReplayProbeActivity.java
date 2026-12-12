package org.example.cameraruntimeprobe;

import android.Manifest;
import android.app.Activity;
import android.content.pm.PackageManager;
import android.graphics.ImageFormat;
import android.graphics.Bitmap;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemClock;
import android.media.MediaMetadataRetriever;
import android.media.MediaExtractor;
import android.media.MediaFormat;

import org.json.JSONObject;
import org.json.JSONArray;

import java.util.Collections;
import java.util.Arrays;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

public final class ReplayProbeActivity extends Activity {
    private static final double CONTENT_DELTA_LIMIT = 36.0;
    private static final double NATURALIZED_PAIR_DELTA_LIMIT = 12.0;
    private static final double FAITHFUL_PAIR_DELTA_LIMIT = 6.0;
    private static final double ADVANCE_DELTA_MINIMUM = 3.0;
    private HandlerThread callbacks;
    private Handler handler;
    private LoopCollectionEvidence loopCollectionEvidence;
    private SourceIndexReopenPlan reopenCollectionEvidence;

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        callbacks = new HandlerThread("video-loop-callbacks");
        callbacks.start();
        handler = new Handler(callbacks.getLooper());
        new Thread(this::runProbe, "video-loop-probe").start();
    }

    private void runProbe() {
        JSONObject report = new JSONObject();
        MediaMetadataRetriever reference = null;
        String id = getIntent().getStringExtra("cameraId");
        boolean snapshot = getIntent().getBooleanExtra("snapshot", false);
        String probeName = snapshot ? "video-snapshot" : "video-advance-loop";
        try {
            if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
                throw new SecurityException("permission unavailable");
            }
            if (!"0".equals(id) && !"1".equals(id)) {
                throw new IllegalArgumentException("invalid camera id");
            }
            String expectedMode = getIntent().getStringExtra("expectedMode");
            if (!"faithful".equals(expectedMode) && !"naturalized".equals(expectedMode)) {
                throw new IllegalArgumentException("invalid expected mode");
            }
            String referenceVideo = getIntent().getStringExtra("referenceVideo");
            if (referenceVideo == null || referenceVideo.isEmpty()) {
                throw new IllegalArgumentException("reference video required");
            }
            reference = new MediaMetadataRetriever();
            reference.setDataSource(referenceVideo);
            ReferenceMetadata metadata = inspectReference(referenceVideo, reference);

            long claimedDurationMs = getIntent().getLongExtra("durationMs", 0L);
            int claimedWidth = getIntent().getIntExtra("videoWidth", 0);
            int claimedHeight = getIntent().getIntExtra("videoHeight", 0);
            int claimedRotation = getIntent().getIntExtra("videoRotation", -1);
            String claimedMime = getIntent().getStringExtra("videoMime");
            boolean metadataCoherent = claimedDurationMs == metadata.durationMs
                    && claimedWidth == metadata.width
                    && claimedHeight == metadata.height
                    && claimedRotation == metadata.rotation
                    && metadata.trackMime.equals(claimedMime);
            if (!metadataCoherent) {
                throw new IllegalArgumentException("video metadata mismatch");
            }

            if (snapshot) {
                report = captureSnapshot(id, metadata, reference);
                report.put("probe", probeName);
                report.put("mode", expectedMode);
                report.put("metadataCoherent", true);
                report.put("ok", report.getBoolean("captureCompleted")
                        && report.getBoolean("contentMatched"));
            } else {
                long minimumWindowMs = metadata.durationMs + 2000L;
                long requestedWindowMs = getIntent().getLongExtra("windowMs", 0L);
                long windowMs = requestedWindowMs == 0L ? minimumWindowMs : requestedWindowMs;
                if (windowMs < minimumWindowMs || windowMs > 300000L) {
                    throw new IllegalArgumentException("invalid replay window");
                }
                report = capture(id, metadata, windowMs, expectedMode, reference, referenceVideo);
                report.put("probe", probeName);
                report.put("mode", expectedMode);
                report.put("metadataCoherent", true);
                report.put("ok", report.getBoolean("advancing")
                        && report.getBoolean("loopObserved")
                        && report.getBoolean("timestampsMonotonic")
                        && report.getBoolean("continuedThroughWindow")
                        && report.getBoolean("contentMatched")
                        && report.getBoolean("modeMatched")
                        && report.getBoolean("reopenMatched"));
            }
        } catch (Throwable error) {
            report = ProbeIo.failure(probeName, error);
            try {
                report.put("cameraId", id);
            } catch (Throwable ignored) { }
        } finally {
            if (reference != null) {
                try {
                    reference.release();
                } catch (java.io.IOException ignored) { }
            }
        }
        appendLoopCollectionTelemetry(report);
        appendReopenCollectionTelemetry(report);
        ProbeIo.write(this, "replay.json", report);
        runOnUiThread(() -> {
            callbacks.quitSafely();
            finish();
        });
    }

    private JSONObject captureSnapshot(String id, ReferenceMetadata metadata,
            MediaMetadataRetriever reference) throws Exception {
        CameraManager manager = getSystemService(CameraManager.class);
        CameraCharacteristics characteristics = manager.getCameraCharacteristics(id);
        Integer sensorOrientation =
                characteristics.get(CameraCharacteristics.SENSOR_ORIENTATION);
        int cameraRotation = sensorOrientation == null
                ? 0 : (360 - sensorOrientation) % 360;
        CameraDevice device = CameraSupport.open(manager, id, handler);
        try (CameraSupport.FrameReader reader = new CameraSupport.FrameReader(
                320, 240, ImageFormat.YUV_420_888, 4, handler)) {
            CameraCaptureSession session = CameraSupport.configure(
                    device, Collections.singletonList(reader.surface()), handler);
            try {
                CaptureRequest.Builder builder =
                        recordRequest(device, reader, sensorOrientation);
                captureFrame(session, builder, reader);
                CameraSupport.Frame frame = captureFrame(session, builder, reader);
                long offsetMs = referenceOffset(
                        reference, frame, metadata, cameraRotation);
                double contentDelta = referenceDelta(
                        reference, frame, offsetMs, metadata, cameraRotation);
                JSONObject result = new JSONObject();
                result.put("cameraId", id);
                result.put("captureCompleted", true);
                result.put("contentMatched", contentDelta <= CONTENT_DELTA_LIMIT);
                result.put("contentDelta", contentDelta);
                return result;
            } finally {
                session.close();
            }
        } finally {
            device.close();
        }
    }

    private JSONObject capture(String id, ReferenceMetadata metadata, long windowMs,
            String expectedMode, MediaMetadataRetriever reference,
            String referenceVideo) throws Exception {
        long[] referencePresentationUs = inspectPresentationTimes(referenceVideo, metadata.durationUs);
        CameraManager manager = getSystemService(CameraManager.class);
        CameraCharacteristics characteristics = manager.getCameraCharacteristics(id);
        Integer sensorOrientation =
                characteristics.get(CameraCharacteristics.SENSOR_ORIENTATION);
        int cameraRotation = sensorOrientation == null
                ? 0 : (360 - sensorOrientation) % 360;
        Integer timestampSource = characteristics.get(
                CameraCharacteristics.SENSOR_INFO_TIMESTAMP_SOURCE);
        if (timestampSource == null || timestampSource
                != CameraCharacteristics.SENSOR_INFO_TIMESTAMP_SOURCE_REALTIME) {
            throw new IllegalArgumentException("replay requires elapsed realtime sensor timestamps");
        }
        long periodNs = Math.multiplyExact(metadata.durationUs, 1000L);
        long spacingMs = Math.min(250L, Math.max(80L, metadata.durationMs / 10L));
        long advanceOffsetMs = Math.min(metadata.durationMs - 80L,
                Math.max(spacingMs * 3L, metadata.durationMs / 3L));
        long[] sourceOffsets = {0L, spacingMs, spacingMs * 2L, advanceOffsetMs};
        CameraSupport.Frame[] early = new CameraSupport.Frame[sourceOffsets.length];
        CameraSupport.Frame[] loop = new CameraSupport.Frame[sourceOffsets.length];
        boolean monotonic = true;
        boolean contentMatched = true;
        double maximumContentDelta = 0.0;
        long priorTimestamp = -1L;

        CameraDevice device = CameraSupport.open(manager, id, handler);
        try (CameraSupport.FrameReader reader = new CameraSupport.FrameReader(
                320, 240, ImageFormat.YUV_420_888, 4, handler)) {
            CameraCaptureSession session = CameraSupport.configure(
                    device, Collections.singletonList(reader.surface()), handler);
            try {
                CaptureRequest.Builder builder = recordRequest(
                        device, reader, sensorOrientation);
                CameraSupport.Frame warmup = captureFrame(session, builder, reader);
                priorTimestamp = warmup.timestamp;
                for (int index = 0; index < sourceOffsets.length; ++index) {
                    if (index > 0) {
                        sleepUntilSensorTimestamp(early[0].timestamp
                                + sourceOffsets[index] * 1000000L);
                    }
                    early[index] = captureFrame(session, builder, reader);
                    monotonic &= early[index].timestamp > priorTimestamp;
                    priorTimestamp = early[index].timestamp;
                }
                loop = collectSourceIndexLoop(session, builder, reader, early,
                        referencePresentationUs, metadata.durationUs, warmup.timestamp,
                        Math.addExact(early[0].timestamp, Math.multiplyExact(windowMs, 1000000L)));
                for (CameraSupport.Frame frame : loop) {
                    monotonic &= frame.timestamp > priorTimestamp;
                    priorTimestamp = frame.timestamp;
                }

                sleepUntilSensorTimestamp(early[0].timestamp + windowMs * 1000000L);
                CameraSupport.Frame continued = captureFrame(session, builder, reader);
                monotonic &= continued.timestamp > priorTimestamp;
                CameraSupport.Frame firstFrame = early[0];
                session.close();
                device.close();
                waitForAvailable(manager, id);
                CameraSupport.Frame[] reopenedCapture = captureReopened(
                        manager, id, sensorOrientation,
                        referencePresentationUs, metadata.durationUs,
                        firstFrame.timestamp, warmup.timestamp);
                CameraSupport.Frame reopened = reopenedCapture[1];
                for (int index = 0; index < early.length; ++index) {
                    double delta = referenceDeltaAtSensorPhase(reference, early[index],
                            warmup.timestamp,
                            metadata, cameraRotation);
                    maximumContentDelta = Math.max(maximumContentDelta, delta);
                    contentMatched &= delta <= CONTENT_DELTA_LIMIT;
                }

                for (int index = 0; index < sourceOffsets.length; ++index) {
                    double delta = referenceDeltaAtSensorPhase(reference, loop[index],
                            warmup.timestamp,
                            metadata, cameraRotation);
                    maximumContentDelta = Math.max(maximumContentDelta, delta);
                    contentMatched &= delta <= CONTENT_DELTA_LIMIT;
                }

                // Every additional capture keeps the original content36 path.
                // All retriever work remains after continued and reopen captures.
                for (CameraSupport.Frame candidate : loopCollectionEvidence.candidates) {
                    double delta = referenceDeltaAtSensorPhase(reference, candidate,
                            warmup.timestamp, metadata, cameraRotation);
                    loopCollectionEvidence.contentDeltas.add(delta);
                    maximumContentDelta = Math.max(maximumContentDelta, delta);
                    contentMatched &= delta <= CONTENT_DELTA_LIMIT;
                }

                double continuedDelta = referenceDeltaAtSensorPhase(reference, continued,
                        warmup.timestamp, metadata, cameraRotation);
                maximumContentDelta = Math.max(maximumContentDelta, continuedDelta);
                contentMatched &= continuedDelta <= CONTENT_DELTA_LIMIT;

                double maximumPairDelta = 0.0;
                double minimumPairDelta = Double.POSITIVE_INFINITY;
                int exactPairs = 0;
                int varyingPairs = 0;
                for (int index = 0; index < early.length; ++index) {
                    double pairDelta =
                            CameraSupport.meanDelta(early[index].sample, loop[index].sample);
                    maximumPairDelta = Math.max(maximumPairDelta, pairDelta);
                    minimumPairDelta = Math.min(minimumPairDelta, pairDelta);
                    if (early[index].fingerprint == loop[index].fingerprint
                            && Arrays.equals(early[index].sample, loop[index].sample)) {
                        ++exactPairs;
                    }
                    if (early[index].fingerprint != loop[index].fingerprint
                            && pairDelta > 0.0
                            && pairDelta <= NATURALIZED_PAIR_DELTA_LIMIT) {
                        ++varyingPairs;
                    }
                }
                boolean faithfulPairs = exactPairs >= early.length - 1
                        && maximumPairDelta <= FAITHFUL_PAIR_DELTA_LIMIT;
                boolean naturalizedPairs = varyingPairs == early.length;
                boolean modeMatched = "faithful".equals(expectedMode)
                        ? faithfulPairs : naturalizedPairs;
                double advanceDelta =
                        CameraSupport.meanDelta(early[0].sample,
                                early[early.length - 1].sample);
                double postLoopAdvanceDelta =
                        CameraSupport.meanDelta(loop[0].sample,
                                loop[loop.length - 1].sample);
                // Criterion v2: exact input frames at BOTH actual sensor
                // phases, acquired only after all captures (including reopen).
                // These references are independent of the content-neighbor
                // pixel search above and of every captured score.
                byte[][] earlyReference = new byte[early.length][];
                byte[][] loopReference = new byte[loop.length][];
                int[] earlyReferenceIndices = new int[early.length];
                int[] loopReferenceIndices = new int[loop.length];
                for (int index = 0; index < early.length; ++index) {
                    int earlyIndex = referenceFrameIndexAtSensorPhase(referencePresentationUs,
                            metadata.durationUs, early[index].timestamp, warmup.timestamp);
                    int loopIndex = referenceFrameIndexAtSensorPhase(referencePresentationUs,
                            metadata.durationUs, loop[index].timestamp, warmup.timestamp);
                    earlyReferenceIndices[index] = earlyIndex;
                    loopReferenceIndices[index] = loopIndex;
                    earlyReference[index] = exactProgressReferenceSample(
                            reference, earlyIndex, metadata, cameraRotation);
                    loopReference[index] = loopIndex == earlyIndex ? earlyReference[index]
                            : exactProgressReferenceSample(reference, loopIndex, metadata, cameraRotation);
                }
                double[] earlyExact = new double[4], loopExact = new double[4];
                for (int i = 0; i < 4; ++i) {
                    earlyExact[i] = CameraSupport.meanDelta(early[i].sample, earlyReference[i]);
                    loopExact[i] = CameraSupport.meanDelta(loop[i].sample, loopReference[i]);
                }
                loopCollectionEvidence.earlyExactReferenceDeltas = earlyExact;
                loopCollectionEvidence.loopExactReferenceDeltas = loopExact;
                int[] progressPair = coupledReferenceProgressPair(earlyReference, loopReference);
                double earlyReferenceDelta = CameraSupport.meanDelta(
                        earlyReference[progressPair[0]], earlyReference[progressPair[1]]);
                double loopReferenceDelta = CameraSupport.meanDelta(
                        loopReference[progressPair[0]], loopReference[progressPair[1]]);
                boolean advancing = referenceSelectedAdvancing(early, progressPair, earlyReferenceDelta);
                boolean postLoopAdvancing = referenceSelectedAdvancing(loop, progressPair, loopReferenceDelta);

                double reopenContentDelta = referenceDeltaAtSensorPhase(reference, reopened,
                        reopenedCapture[0].timestamp, metadata, cameraRotation);
                contentMatched &= reopenContentDelta <= CONTENT_DELTA_LIMIT;
                maximumContentDelta =
                        Math.max(maximumContentDelta, reopenContentDelta);
                double reopenPairDelta =
                        CameraSupport.meanDelta(firstFrame.sample, reopened.sample);
                boolean faithfulReopen =
                        reopenPairDelta <= FAITHFUL_PAIR_DELTA_LIMIT;
                boolean naturalizedReopen = firstFrame.fingerprint != reopened.fingerprint
                        && reopenPairDelta > 0.0
                        && reopenPairDelta <= NATURALIZED_PAIR_DELTA_LIMIT;
                boolean reopenMatched = "faithful".equals(expectedMode)
                        ? faithfulReopen : naturalizedReopen;

                JSONObject result = new JSONObject();
                result.put("cameraId", id);
                result.put("advancing", advancing);
                result.put("loopObserved", postLoopAdvancing && modeMatched);
                result.put("postLoopAdvancing", postLoopAdvancing);
                result.put("timestampsMonotonic", monotonic);
                result.put("continuedThroughWindow", continued.bytes > 0);
                result.put("contentMatched", contentMatched);
                result.put("modeMatched", modeMatched);
                result.put("reopenMatched", reopenMatched);
                result.put("correspondingPairCount", early.length);
                result.put("exactPairCount", exactPairs);
                result.put("varyingPairCount", varyingPairs);
                result.put("maximumContentDelta", maximumContentDelta);
                result.put("maximumCorrespondingDelta", maximumPairDelta);
                result.put("minimumCorrespondingDelta", minimumPairDelta);
                result.put("reopenDelta", reopenPairDelta);
                result.put("windowSeconds", windowMs / 1000L);
                result.put("referenceSelectedProgressV2", true);
                JSONObject progressCriterion = new JSONObject();
                progressCriterion.put("versionCount", 2);
                progressCriterion.put("sourceOnlyPairSelection", true);
                progressCriterion.put("bothActualCyclesReferenceSelection", true);
                progressCriterion.put("sampleCount", early.length);
                progressCriterion.put("referenceSampleCount", early.length + loop.length);
                progressCriterion.put("candidatePairCount", 6);
                progressCriterion.put("firstSampleIndexCount", progressPair[0]);
                progressCriterion.put("secondSampleIndexCount", progressPair[1]);
                progressCriterion.put("referenceDelta", Math.min(earlyReferenceDelta, loopReferenceDelta));
                progressCriterion.put("earlyReferenceDelta", earlyReferenceDelta);
                progressCriterion.put("loopReferenceDelta", loopReferenceDelta);
                progressCriterion.put("earlyDelta", CameraSupport.meanDelta(
                        early[progressPair[0]].sample, early[progressPair[1]].sample));
                progressCriterion.put("loopDelta", CameraSupport.meanDelta(
                        loop[progressPair[0]].sample, loop[progressPair[1]].sample));
                progressCriterion.put("earlySourceFrameIndexCount", new JSONArray(earlyReferenceIndices));
                progressCriterion.put("loopSourceFrameIndexCount", new JSONArray(loopReferenceIndices));
                progressCriterion.put("exactSourceDurationMicroseconds", metadata.durationUs);
                result.put("progressCriterion", progressCriterion);
                JSONObject endpoints = new JSONObject();
                endpoints.put("usedForAcceptance", false);
                endpoints.put("advanceDelta", advanceDelta);
                endpoints.put("postLoopAdvanceDelta", postLoopAdvanceDelta);
                endpoints.put("earlyReferenceDelta", CameraSupport.meanDelta(
                        earlyReference[0], earlyReference[earlyReference.length - 1]));
                endpoints.put("loopReferenceDelta", CameraSupport.meanDelta(
                        loopReference[0], loopReference[loopReference.length - 1]));
                endpoints.put("earlyEndpointFingerprintEqual",
                        early[0].fingerprint == early[early.length - 1].fingerprint);
                endpoints.put("loopEndpointFingerprintEqual",
                        loop[0].fingerprint == loop[loop.length - 1].fingerprint);
                result.put("endpointDiagnostics", endpoints);
                return result;
            } finally {
                session.close();
            }
        } finally {
            device.close();
        }
    }


    // Acquisition uses only the source timeline and actual SENSOR timestamps.
    // Pixel comparisons occur later and cannot influence this plan.
    static final class SourceIndexLoopPlan {
        static final int MAX_CANDIDATES = 256;
        final long[] pointsUs;
        final long durationUs, epochNs, periodNs, targetCycle, deadlineNs;
        final int[] wanted = new int[4];
        final long[] windowStartNanoseconds = new long[4];
        final long[] windowEndNanoseconds = new long[4];
        int accepted, candidateCount, failureCode;
        long lastSensorNs;

        SourceIndexLoopPlan(long[] points, long duration, long epoch,
                long[] earlyNs, long deadline) {
            if (earlyNs == null || earlyNs.length != 4) {
                throw fail(1);
            }
            pointsUs = points.clone();
            durationUs = duration;
            epochNs = epoch;
            periodNs = Math.multiplyExact(duration, 1000L);
            deadlineNs = deadline;
            long earlyCycle = sourceCycleCount(earlyNs[0], epoch, periodNs);
            for (int i = 0; i < 4; ++i) {
                wanted[i] = referenceFrameIndexAtSensorPhase(points, duration, earlyNs[i], epoch);
                if (sourceCycleCount(earlyNs[i], epoch, periodNs) != earlyCycle
                        || i > 0 && (earlyNs[i] <= earlyNs[i - 1]
                        || wanted[i] <= wanted[i - 1])) {
                    throw fail(1);
                }
            }
            targetCycle = Math.addExact(earlyCycle, 1L);
            long base = Math.addExact(epoch, Math.multiplyExact(targetCycle, periodNs));
            for (int i = 0; i < 4; ++i) {
                // The existing floor lookup maps phase before points[0] to 0.
                long lowerUs = wanted[i] == 0 ? 0L : points[wanted[i]];
                long upperUs = wanted[i] + 1 == points.length
                        ? duration : points[wanted[i] + 1];
                windowStartNanoseconds[i] = Math.addExact(base, Math.multiplyExact(lowerUs, 1000L));
                windowEndNanoseconds[i] = Math.addExact(base, Math.multiplyExact(upperUs, 1000L));
                if (windowEndNanoseconds[i] <= windowStartNanoseconds[i]
                        || windowStartNanoseconds[i] > deadline) throw fail(1);
            }
            lastSensorNs = earlyNs[3];
        }

        IllegalStateException fail(int code) {
            failureCode = code;
            return new IllegalStateException("source-index loop collection failure " + code);
        }

        void beforeCapture(long nowNs) {
            if (nowNs > deadlineNs) throw fail(3);
            if (candidateCount >= MAX_CANDIDATES) throw fail(4);
            if (accepted >= 4) throw fail(7);
        }

        boolean observe(long sensorNs, long receivedNs) {
            if (candidateCount >= MAX_CANDIDATES) throw fail(4);
            ++candidateCount;
            // Logical rejection after an unchanged, potentially blocking call.
            // This is not a new preemptive per-window capture timeout.
            if (receivedNs > deadlineNs || sensorNs > deadlineNs) throw fail(3);
            if (sensorNs <= lastSensorNs) throw fail(2);
            lastSensorNs = sensorNs;
            if (sourceCycleCount(sensorNs, epochNs, periodNs) != targetCycle) throw fail(5);
            int index = referenceFrameIndexAtSensorPhase(pointsUs, durationUs, sensorNs, epochNs);
            if (sensorNs >= windowEndNanoseconds[accepted] || index > wanted[accepted]) throw fail(6);
            if (index < wanted[accepted]) return false;
            if (sensorNs < windowStartNanoseconds[accepted]) throw fail(6);
            ++accepted;
            return true;
        }
    }

    static long sourceCycleCount(long timestampNs, long epochNs, long periodNs) {
        if (periodNs <= 0L || timestampNs < epochNs) {
            throw new IllegalArgumentException("invalid source cycle");
        }
        return (timestampNs - epochNs) / periodNs;
    }

    private static final class LoopCollectionEvidence {
        final CameraSupport.Frame[] early;
        final long[] pointsUs;
        final long durationUs, epochNs, deadlineNs;
        final java.util.ArrayList<CameraSupport.Frame> candidates = new java.util.ArrayList<>();
        final java.util.ArrayList<Long> sendNs = new java.util.ArrayList<>();
        final java.util.ArrayList<Long> receiveNs = new java.util.ArrayList<>();
        final java.util.ArrayList<Double> contentDeltas = new java.util.ArrayList<>();
        final int[] selectedCandidateIndices = {-1, -1, -1, -1};
        SourceIndexLoopPlan plan;
        double[] earlyExactReferenceDeltas, loopExactReferenceDeltas;

        LoopCollectionEvidence(CameraSupport.Frame[] frames, long[] points,
                long duration, long epoch, long deadline) {
            early = frames.clone(); pointsUs = points.clone();
            durationUs = duration; epochNs = epoch; deadlineNs = deadline;
        }

        JSONObject telemetry() throws Exception {
            JSONObject out = new JSONObject();
            out.put("versionCount", 1);
            out.put("sourceIndexOnlyFirstMatch", true);
            out.put("extraCycleRetryAllowed", false);
            out.put("logicalDeadlineNanoseconds", deadlineNs);
            out.put("hardPreemptiveWindowTimeoutClaimed", false);
            out.put("maximumCandidateCount", SourceIndexLoopPlan.MAX_CANDIDATES);
            out.put("candidateCount", candidates.size());
            out.put("acceptedPairCount", plan == null ? 0 : plan.accepted);
            out.put("failureCodeCount", plan == null ? 1 : plan.failureCode);
            out.put("complete", plan != null && plan.accepted == 4 && plan.failureCode == 0);
            out.put("exactSourceDurationMicroseconds", durationUs);
            JSONArray earlyTs = new JSONArray(), earlyIndex = new JSONArray(), earlyCycle = new JSONArray();
            long period = Math.multiplyExact(durationUs, 1000L);
            for (CameraSupport.Frame frame : early) {
                earlyTs.put(frame.timestamp);
                earlyIndex.put(referenceFrameIndexAtSensorPhase(pointsUs, durationUs, frame.timestamp, epochNs));
                earlyCycle.put(sourceCycleCount(frame.timestamp, epochNs, period));
            }
            out.put("earlySensorTimestampNanoseconds", earlyTs);
            out.put("earlySourceFrameIndexCount", earlyIndex);
            out.put("earlyCycleCount", earlyCycle);
            JSONArray candidateTs = new JSONArray(), candidateIndex = new JSONArray(), candidateCycle = new JSONArray();
            for (CameraSupport.Frame frame : candidates) {
                candidateTs.put(frame.timestamp);
                candidateIndex.put(referenceFrameIndexAtSensorPhase(pointsUs, durationUs, frame.timestamp, epochNs));
                candidateCycle.put(sourceCycleCount(frame.timestamp, epochNs, period));
            }
            out.put("candidateSensorTimestampNanoseconds", candidateTs);
            out.put("candidateSourceFrameIndexCount", candidateIndex);
            out.put("candidateCycleCount", candidateCycle);
            out.put("captureSendNanoseconds", new JSONArray(sendNs));
            out.put("captureReceiveNanoseconds", new JSONArray(receiveNs));
            out.put("selectedCandidateIndexCount", new JSONArray(selectedCandidateIndices));
            out.put("candidateContentComparedCount", contentDeltas.size());
            out.put("candidateContentDelta", new JSONArray(contentDeltas));
            if (plan != null) {
                out.put("targetCycleCount", plan.targetCycle);
                out.put("windowStartNanoseconds", new JSONArray(plan.windowStartNanoseconds));
                out.put("windowEndNanoseconds", new JSONArray(plan.windowEndNanoseconds));
            }
            JSONArray pairs = new JSONArray();
            for (int i = 0; i < 4; ++i) {
                int selected = selectedCandidateIndices[i];
                if (selected < 0) continue;
                CameraSupport.Frame frame = candidates.get(selected);
                JSONObject pair = new JSONObject();
                pair.put("pairIndexCount", i);
                pair.put("earlySensorTimestampNanoseconds", early[i].timestamp);
                pair.put("loopSensorTimestampNanoseconds", frame.timestamp);
                pair.put("earlySourceFrameIndexCount", earlyIndex.getInt(i));
                pair.put("loopSourceFrameIndexCount", candidateIndex.getInt(selected));
                pair.put("correspondingDelta", CameraSupport.meanDelta(early[i].sample, frame.sample));
                if (earlyExactReferenceDeltas != null && loopExactReferenceDeltas != null) {
                    pair.put("earlyExactReferenceDelta", earlyExactReferenceDeltas[i]);
                    pair.put("loopExactReferenceDelta", loopExactReferenceDeltas[i]);
                }
                pairs.put(pair);
            }
            out.put("pairMeasurements", pairs);
            out.put("exactReferenceContentAvailable", earlyExactReferenceDeltas != null && loopExactReferenceDeltas != null);
            return out;
        }
    }

    private CameraSupport.Frame[] collectSourceIndexLoop(CameraCaptureSession session,
            CaptureRequest.Builder builder, CameraSupport.FrameReader reader,
            CameraSupport.Frame[] early, long[] pointsUs, long durationUs,
            long epochNs, long logicalDeadlineNs) throws Exception {
        LoopCollectionEvidence evidence = new LoopCollectionEvidence(
                early, pointsUs, durationUs, epochNs, logicalDeadlineNs);
        loopCollectionEvidence = evidence;
        long[] earlyNs = new long[4];
        for (int i = 0; i < 4; ++i) earlyNs[i] = early[i].timestamp;
        SourceIndexLoopPlan plan = new SourceIndexLoopPlan(
                pointsUs, durationUs, epochNs, earlyNs, logicalDeadlineNs);
        evidence.plan = plan;
        CameraSupport.Frame[] selected = new CameraSupport.Frame[4];
        while (plan.accepted < 4) {
            // No pre-target request can consume the next wanted decoder window.
            sleepUntilSensorTimestamp(plan.windowStartNanoseconds[plan.accepted]);
            long sent = SystemClock.elapsedRealtimeNanos();
            plan.beforeCapture(sent);
            CameraSupport.Frame candidate = captureFrame(session, builder, reader);
            long received = SystemClock.elapsedRealtimeNanos();
            evidence.candidates.add(candidate);
            evidence.sendNs.add(sent); evidence.receiveNs.add(received);
            int slot = plan.accepted;
            if (plan.observe(candidate.timestamp, received)) {
                selected[slot] = candidate;
                evidence.selectedCandidateIndices[slot] = evidence.candidates.size() - 1;
            }
        }
        return selected;
    }

    private void appendLoopCollectionTelemetry(JSONObject report) {
        if (loopCollectionEvidence == null) return;
        try {
            report.put("loopCollection", loopCollectionEvidence.telemetry());
        } catch (Throwable error) {
            try { report.put("loopCollectionTraceIncomplete", true); }
            catch (Throwable ignored) { }
        }
    }

    static int[] coupledReferenceProgressPair(byte[][] early, byte[][] loop) {
        if (early == null || loop == null || early.length != 4 || loop.length != 4) {
            throw new IllegalArgumentException("four references per actual cycle required");
        }
        for (byte[][] cycle : new byte[][][] {early, loop}) {
            for (byte[] sample : cycle) {
                if (sample == null || sample.length != 16 * 12 * 3) {
                    throw new IllegalArgumentException("complete source reference sample required");
                }
            }
        }
        int first = 0, second = 1;
        double maximum = -1.0;
        for (int left = 0; left < 3; ++left) {
            for (int right = left + 1; right < 4; ++right) {
                double earlyDelta = CameraSupport.meanDelta(early[left], early[right]);
                double loopDelta = CameraSupport.meanDelta(loop[left], loop[right]);
                double coupled = Math.min(earlyDelta, loopDelta);
                if (!Double.isFinite(coupled) || coupled < 0.0) {
                    throw new IllegalArgumentException("finite reference contrast required");
                }
                // Strict improvement preserves the first lexicographic tie.
                if (coupled > maximum) {
                    maximum = coupled;
                    first = left;
                    second = right;
                }
            }
        }
        return new int[] {first, second};
    }

    static boolean referenceSelectedAdvancing(CameraSupport.Frame[] frames,
            int[] pair, double referenceDelta) {
        if (frames == null || frames.length != 4 || pair == null || pair.length != 2
                || pair[0] < 0 || pair[0] >= pair[1] || pair[1] >= frames.length
                || !Double.isFinite(referenceDelta)) {
            throw new IllegalArgumentException("complete reference-selected progress required");
        }
        CameraSupport.Frame first = frames[pair[0]];
        CameraSupport.Frame second = frames[pair[1]];
        if (first == null || second == null || first.sample == null || second.sample == null
                || first.sample.length != 16 * 12 * 3 || second.sample.length != 16 * 12 * 3) {
            throw new IllegalArgumentException("complete captured progress samples required");
        }
        return referenceDelta >= ADVANCE_DELTA_MINIMUM
                && first.fingerprint != second.fingerprint
                && CameraSupport.meanDelta(first.sample, second.sample) >= ADVANCE_DELTA_MINIMUM;
    }

    static int referenceFrameIndexAtSensorPhase(long[] pointsUs, long durationUs,
            long timestampNs, long epochNs) {
        if (durationUs <= 0L || pointsUs == null || pointsUs.length == 0
                || pointsUs.length > 100000) {
            throw new IllegalArgumentException("source presentation table required");
        }
        long previous = -1L;
        for (long value : pointsUs) {
            if (value < 0L || value >= durationUs || value <= previous) {
                throw new IllegalArgumentException("source presentation table invalid");
            }
            previous = value;
        }
        long phaseUs = sensorPhaseNs(timestampNs, epochNs,
                Math.multiplyExact(durationUs, 1000L)) / 1000L;
        int index = Arrays.binarySearch(pointsUs, phaseUs);
        return index >= 0 ? index : Math.max(0, -index - 2);
    }

    private static long[] inspectPresentationTimes(String path, long durationUs) throws Exception {
        MediaExtractor extractor = new MediaExtractor();
        try {
            extractor.setDataSource(path);
            for (int track = 0; track < extractor.getTrackCount(); ++track) {
                MediaFormat format = extractor.getTrackFormat(track);
                String mime = format.getString(MediaFormat.KEY_MIME);
                if (mime == null || !mime.startsWith("video/")) continue;
                if (format.getLong(MediaFormat.KEY_DURATION) != durationUs) {
                    throw new IllegalArgumentException("source timeline duration mismatch");
                }
                extractor.selectTrack(track);
                java.util.TreeSet<Long> points = new java.util.TreeSet<>();
                for (int count = 0; ; ++count) {
                    long value = extractor.getSampleTime();
                    if (value < 0L) break;
                    if (count >= 100000 || value >= durationUs || !points.add(value)) {
                        throw new IllegalArgumentException("source PTS table invalid");
                    }
                    if (!extractor.advance()) break;
                }
                if (points.isEmpty()) throw new IllegalArgumentException("source PTS table empty");
                long[] result = new long[points.size()];
                int index = 0;
                for (long value : points) result[index++] = value;
                return result;
            }
            throw new IllegalArgumentException("source video track missing");
        } finally {
            extractor.release();
        }
    }

    private static byte[] exactProgressReferenceSample(MediaMetadataRetriever reference,
            int frameIndex, ReferenceMetadata metadata, int cameraRotation) {
        Bitmap bitmap = reference.getFrameAtIndex(frameIndex);
        if (bitmap == null) throw new IllegalStateException("source reference frame unavailable");
        try {
            return CameraSupport.transformedBitmapSample(bitmap, 320, 240,
                    referenceBitmapRotation(metadata, bitmap, cameraRotation));
        } finally {
            bitmap.recycle();
        }
    }

    private CameraSupport.Frame[] captureReopened(CameraManager manager, String id,
            Integer sensorOrientation, long[] pointsUs, long durationUs,
            long originalSensorNs, long originalEpochNs) throws Exception {
        CameraDevice device = CameraSupport.open(manager, id, handler);
        try (CameraSupport.FrameReader reader = new CameraSupport.FrameReader(
                320, 240, ImageFormat.YUV_420_888, 4, handler)) {
            CameraCaptureSession session = CameraSupport.configure(
                    device, Collections.singletonList(reader.surface()), handler);
            try {
                CaptureRequest.Builder builder =
                        recordRequest(device, reader, sensorOrientation);
                CameraSupport.Frame warmup = captureFrame(session, builder, reader);
                SourceIndexReopenPlan plan = new SourceIndexReopenPlan(pointsUs,
                        durationUs, originalSensorNs, originalEpochNs, warmup.timestamp,
                        SystemClock.elapsedRealtimeNanos());
                reopenCollectionEvidence = plan;
                sleepUntilSensorTimestamp(plan.captureAtNs);
                plan.beforeCapture(SystemClock.elapsedRealtimeNanos());
                CameraSupport.Frame frame = captureFrame(session, builder, reader);
                plan.observe(frame.timestamp, SystemClock.elapsedRealtimeNanos());
                return new CameraSupport.Frame[] {warmup, frame};
            } finally {
                session.close();
            }
        } finally {
            device.close();
        }
    }

    // First eligible fixed midpoint, exactly one candidate, source PTS only.
    static final class SourceIndexReopenPlan {
        final long[] pointsUs;
        final long durationUs, epochNs, periodNs, plannedAtNs;
        final long targetCycle, windowStartNs, windowEndNs, captureAtNs;
        final int targetIndex;
        long beforeCaptureNs, sensorNs, receivedNs;
        int candidateCount, failureCode;
        boolean accepted;

        SourceIndexReopenPlan(long[] points, long duration, long originalSensor,
                long originalEpoch, long epoch, long now) {
            if (epoch < 0L || now < epoch) throw fail(1);
            targetIndex = referenceFrameIndexAtSensorPhase(points, duration,
                    originalSensor, originalEpoch);
            pointsUs = points.clone();
            durationUs = duration;
            epochNs = epoch;
            periodNs = Math.multiplyExact(duration, 1000L);
            plannedAtNs = now;
            long lower = targetIndex == 0 ? 0L : points[targetIndex];
            long upper = targetIndex + 1 == points.length
                    ? duration : points[targetIndex + 1];
            long lowerNs = Math.multiplyExact(lower, 1000L);
            long upperNs = Math.multiplyExact(upper, 1000L);
            if (upperNs <= lowerNs) throw fail(1);
            long middle = Math.addExact(lowerNs, (upperNs - lowerNs) / 2L);
            long cycle = sourceCycleCount(now, epoch, periodNs);
            long base = Math.addExact(epoch, Math.multiplyExact(cycle, periodNs));
            if (Math.addExact(base, middle) < now) {
                cycle = Math.addExact(cycle, 1L);
                base = Math.addExact(epoch, Math.multiplyExact(cycle, periodNs));
            }
            targetCycle = cycle;
            windowStartNs = Math.addExact(base, lowerNs);
            windowEndNs = Math.addExact(base, upperNs);
            captureAtNs = Math.addExact(base, middle);
        }

        IllegalStateException fail(int code) {
            failureCode = code;
            return new IllegalStateException("source-index reopen collection failure " + code);
        }

        void beforeCapture(long now) {
            beforeCaptureNs = now;
            if (candidateCount != 0 || accepted) throw fail(7);
            if (now < captureAtNs) throw fail(3);
            if (now >= windowEndNs) throw fail(2);
        }

        void observe(long sensor, long received) {
            if (candidateCount != 0 || accepted) throw fail(7);
            ++candidateCount;
            sensorNs = sensor;
            receivedNs = received;
            if (sensor < epochNs || received < sensor) throw fail(4);
            if (sourceCycleCount(sensor, epochNs, periodNs) != targetCycle) throw fail(5);
            int actual = referenceFrameIndexAtSensorPhase(pointsUs, durationUs, sensor, epochNs);
            if (actual != targetIndex || sensor < windowStartNs || sensor >= windowEndNs) throw fail(6);
            accepted = true;
        }
    }

    private void appendReopenCollectionTelemetry(JSONObject report) {
        SourceIndexReopenPlan p = reopenCollectionEvidence;
        if (p == null) return;
        try {
            JSONObject out = new JSONObject();
            out.put("versionCount", 1);
            out.put("sourceIndexOnlyFirstMatch", true);
            out.put("fixedWindowMidpointSelection", true);
            out.put("firstEligibleMidpointCycle", true);
            out.put("pixelSelectionPerformed", false);
            out.put("extraCycleRetryAllowed", false);
            out.put("maximumCandidateCount", 1);
            out.put("candidateCount", p.candidateCount);
            out.put("accepted", p.accepted);
            out.put("failureCodeCount", p.failureCode);
            out.put("targetSourceIndexCount", p.targetIndex);
            out.put("targetCycleCount", p.targetCycle);
            out.put("sourceDurationMicroseconds", p.durationUs);
            out.put("epochSensorTimestampNanoseconds", p.epochNs);
            out.put("plannedAtNanoseconds", p.plannedAtNs);
            out.put("windowStartNanoseconds", p.windowStartNs);
            out.put("windowEndNanoseconds", p.windowEndNs);
            out.put("captureAtNanoseconds", p.captureAtNs);
            out.put("beforeCaptureNanoseconds", p.beforeCaptureNs);
            out.put("sensorTimestampNanoseconds", p.sensorNs);
            out.put("receivedNanoseconds", p.receivedNs);
            report.put("reopenCollection", out);
        } catch (Exception ignored) {
            // Observation cannot convert a failed acquisition to success.
        }
    }

    private void waitForAvailable(CameraManager manager, String id) throws Exception {
        CountDownLatch available = new CountDownLatch(1);
        CameraManager.AvailabilityCallback callback =
                new CameraManager.AvailabilityCallback() {
                    @Override public void onCameraAvailable(String availableId) {
                        if (id.equals(availableId)) available.countDown();
                    }
                };
        manager.registerAvailabilityCallback(callback, handler);
        try {
            if (!available.await(5L, TimeUnit.SECONDS)) {
                throw new IllegalStateException("camera reopen timed out");
            }
        } finally {
            manager.unregisterAvailabilityCallback(callback);
        }
    }

    private static CaptureRequest.Builder recordRequest(CameraDevice device,
            CameraSupport.FrameReader reader, Integer sensorOrientation) throws Exception {
        CaptureRequest.Builder builder =
                device.createCaptureRequest(CameraDevice.TEMPLATE_RECORD);
        builder.addTarget(reader.surface());
        if (sensorOrientation != null) {
            builder.set(CaptureRequest.JPEG_ORIENTATION, sensorOrientation);
        }
        return builder;
    }

    private CameraSupport.Frame captureFrame(CameraCaptureSession session,
            CaptureRequest.Builder builder, CameraSupport.FrameReader reader) throws Exception {
        long timestamp = CameraSupport.capture(session, builder.build(), handler);
        CameraSupport.Frame frame = reader.take();
        if (frame.bytes <= 0 || frame.timestamp != timestamp
                || frame.sample.length != CameraSupport.SAMPLE_BYTES) {
            throw new IllegalStateException("invalid video frame");
        }
        return frame;
    }

    private static ReferenceMetadata inspectReference(String path,
            MediaMetadataRetriever retriever) throws Exception {
        long retrieverDurationMs = parseLongMetadata(
                retriever, MediaMetadataRetriever.METADATA_KEY_DURATION);
        int retrieverWidth = (int) parseLongMetadata(
                retriever, MediaMetadataRetriever.METADATA_KEY_VIDEO_WIDTH);
        int retrieverHeight = (int) parseLongMetadata(
                retriever, MediaMetadataRetriever.METADATA_KEY_VIDEO_HEIGHT);
        String rotationValue = retriever.extractMetadata(
                MediaMetadataRetriever.METADATA_KEY_VIDEO_ROTATION);
        int retrieverRotation = rotationValue == null ? 0
                : normalizeRotation(Integer.parseInt(rotationValue));
        String sourceMime =
                retriever.extractMetadata(MediaMetadataRetriever.METADATA_KEY_MIMETYPE);
        if (retrieverDurationMs < 500L || retrieverWidth <= 0 || retrieverHeight <= 0
                || sourceMime == null || !sourceMime.startsWith("video/")) {
            throw new IllegalArgumentException("invalid reference metadata");
        }

        MediaExtractor extractor = new MediaExtractor();
        try {
            extractor.setDataSource(path);
            for (int index = 0; index < extractor.getTrackCount(); ++index) {
                MediaFormat format = extractor.getTrackFormat(index);
                String mime = format.getString(MediaFormat.KEY_MIME);
                if (mime == null || !mime.startsWith("video/")) continue;
                int width = format.getInteger(MediaFormat.KEY_WIDTH);
                int height = format.getInteger(MediaFormat.KEY_HEIGHT);
                long durationUs = format.getLong(MediaFormat.KEY_DURATION);
                long durationMs = Math.max(1L, (durationUs + 999L) / 1000L);
                int rotation = format.containsKey(MediaFormat.KEY_ROTATION)
                        ? normalizeRotation(format.getInteger(MediaFormat.KEY_ROTATION)) : 0;
                long durationToleranceMs = Math.max(250L, durationMs / 100L);
                if (width != retrieverWidth || height != retrieverHeight
                        || rotation != retrieverRotation
                        || Math.abs(durationMs - retrieverDurationMs) > durationToleranceMs) {
                    throw new IllegalArgumentException("inconsistent reference metadata");
                }
                return new ReferenceMetadata(
                        durationUs, durationMs, width, height, rotation, mime);
            }
            throw new IllegalArgumentException("reference video track missing");
        } finally {
            extractor.release();
        }
    }

    private static long parseLongMetadata(
            MediaMetadataRetriever retriever, int key) {
        String value = retriever.extractMetadata(key);
        if (value == null) throw new IllegalArgumentException("reference metadata missing");
        return Long.parseLong(value);
    }

    private static int normalizeRotation(int value) {
        int rotation = ((value % 360) + 360) % 360;
        if (rotation % 90 != 0) {
            throw new IllegalArgumentException("invalid reference rotation");
        }
        return rotation;
    }

    private static double referenceDeltaAtSensorPhase(MediaMetadataRetriever retriever,
            CameraSupport.Frame frame, long sensorEpochNs, ReferenceMetadata metadata,
            int cameraRotation) {
        long periodNs = Math.multiplyExact(metadata.durationUs, 1000L);
        long phaseNs = sensorPhaseNs(frame.timestamp, sensorEpochNs, periodNs);
        double best = Double.POSITIVE_INFINITY;
        for (long adjustmentMs = -60L; adjustmentMs <= 60L; adjustmentMs += 30L) {
            long candidateNs = (phaseNs + adjustmentMs * 1000000L) % periodNs;
            if (candidateNs < 0L) candidateNs += periodNs;
            best = Math.min(best, referenceFrameDelta(retriever, frame,
                    candidateNs / 1000000L, metadata, cameraRotation));
        }
        return best;
    }

    private static long referenceOffset(MediaMetadataRetriever retriever,
            CameraSupport.Frame frame, ReferenceMetadata metadata, int cameraRotation) {
        long bestOffsetMs = 0L;
        double best = Double.POSITIVE_INFINITY;
        long limitMs = Math.min(400L, metadata.durationMs - 1L);
        for (long candidateMs = 0L; candidateMs <= limitMs; candidateMs += 40L) {
            double delta = referenceFrameDelta(
                    retriever, frame, candidateMs, metadata, cameraRotation);
            if (delta < best) {
                best = delta;
                bestOffsetMs = candidateMs;
            }
        }
        return bestOffsetMs;
    }

    private static double referenceDelta(MediaMetadataRetriever retriever,
            CameraSupport.Frame frame, long offsetMs, ReferenceMetadata metadata,
            int cameraRotation) {
        double best = Double.POSITIVE_INFINITY;
        for (long adjustmentMs = -60L; adjustmentMs <= 60L; adjustmentMs += 30L) {
            long candidateMs = (offsetMs + adjustmentMs) % metadata.durationMs;
            if (candidateMs < 0L) candidateMs += metadata.durationMs;
            best = Math.min(best, referenceFrameDelta(
                    retriever, frame, candidateMs, metadata, cameraRotation));
        }
        return best;
    }

    private static double referenceFrameDelta(MediaMetadataRetriever retriever,
            CameraSupport.Frame frame, long candidateMs, ReferenceMetadata metadata,
            int cameraRotation) {
        Bitmap bitmap = retriever.getFrameAtTime(candidateMs * 1000L,
                MediaMetadataRetriever.OPTION_CLOSEST);
        if (bitmap == null) return Double.POSITIVE_INFINITY;
        try {
            int rotation = referenceBitmapRotation(
                    metadata, bitmap, cameraRotation);
            byte[] sample = CameraSupport.transformedBitmapSample(
                    bitmap, 320, 240, rotation);
            return CameraSupport.meanDelta(frame.sample, sample);
        } finally {
            bitmap.recycle();
        }
    }

    private static int referenceBitmapRotation(ReferenceMetadata metadata,
            Bitmap bitmap, int cameraRotation) {
        boolean swapsAxes = metadata.rotation == 90 || metadata.rotation == 270;
        boolean retrieverAppliedRotation = swapsAxes
                && bitmap.getWidth() == metadata.height
                && bitmap.getHeight() == metadata.width;
        return normalizeRotation(cameraRotation
                + (retrieverAppliedRotation ? 0 : metadata.rotation));
    }

    private static long sensorPhaseNs(long timestampNs, long sensorEpochNs,
            long periodNs) {
        if (periodNs <= 0L || timestampNs < sensorEpochNs) {
            throw new IllegalArgumentException("invalid replay sensor phase");
        }
        return (timestampNs - sensorEpochNs) % periodNs;
    }

    private static long nextPhaseDeadlineNs(long sensorEpochNs, long phaseNs,
            long periodNs, long nowNs) {
        if (periodNs <= 0L || phaseNs < 0L || phaseNs >= periodNs) {
            throw new IllegalArgumentException("invalid reopen sensor phase");
        }
        long deadlineNs = Math.addExact(sensorEpochNs, phaseNs);
        if (deadlineNs <= nowNs) {
            long cycles = (nowNs - deadlineNs) / periodNs + 1L;
            deadlineNs = Math.addExact(deadlineNs, Math.multiplyExact(cycles, periodNs));
        }
        return deadlineNs;
    }

    private static void sleepUntilSensorTimestamp(long deadlineNs) throws InterruptedException {
        long remaining;
        while ((remaining = deadlineNs - SystemClock.elapsedRealtimeNanos()) > 0L) {
            Thread.sleep(remaining / 1000000L, (int) (remaining % 1000000L));
        }
    }

    private static final class ReferenceMetadata {
        final long durationUs;
        final long durationMs;
        final int width;
        final int height;
        final int rotation;
        final String trackMime;

        ReferenceMetadata(long durationUs, long durationMs, int width, int height,
                int rotation, String trackMime) {
            this.durationUs = durationUs;
            this.durationMs = durationMs;
            this.width = width;
            this.height = height;
            this.rotation = rotation;
            this.trackMime = trackMime;
        }
    }
}
