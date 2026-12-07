package org.example.cameraruntimeprobe;

import android.Manifest;
import android.app.Activity;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.ImageFormat;
import android.hardware.HardwareBuffer;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.CaptureResult;
import android.hardware.camera2.params.OutputConfiguration;
import android.media.Image;
import android.media.MediaCodec;
import android.media.MediaExtractor;
import android.media.MediaFormat;
import android.media.MediaMetadataRetriever;
import android.media.MediaRecorder;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemClock;
import android.view.Surface;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.File;
import java.io.RandomAccessFile;
import java.util.ArrayList;
import java.util.TreeSet;
import java.nio.ByteBuffer;
import java.util.Arrays;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import java.util.concurrent.atomic.AtomicReference;

public final class RecorderProbeActivity extends Activity {
    private static final int WIDTH = 320;
    private static final int HEIGHT = 240;
    private static final double CONTENT_DELTA_LIMIT = 32.0;
    private HandlerThread callbacks;
    private Handler handler;

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        callbacks = new HandlerThread("recorder-probe-callbacks");
        callbacks.start();
        handler = new Handler(callbacks.getLooper());
        new Thread(this::runProbe, "recorder-runtime-probe").start();
    }

    private void runProbe() {
        JSONObject report = new JSONObject();
        try {
            if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
                throw new SecurityException("permission unavailable");
            }
            String referencePath = getIntent().getStringExtra("referenceVideo");
            long expectedDurationMs = getIntent().getLongExtra("durationMs", 0L);
            long requestedRecordMs = getIntent().getLongExtra("recordMs", 0L);
            ReferenceVideo reference = null;
            long recordMs = 1500L;
            if (referencePath != null) {
                if (expectedDurationMs < 2000L || requestedRecordMs <= expectedDurationMs
                        || requestedRecordMs > 180000L) {
                    throw new IllegalArgumentException("invalid configured-video window");
                }
                reference = new ReferenceVideo(referencePath, expectedDurationMs);
                recordMs = requestedRecordMs;
                if (recordMs < reference.durationMs + reference.advanceMs + 250L) {
                    throw new IllegalArgumentException("record window does not cross EOF");
                }
            } else if (expectedDurationMs != 0L || requestedRecordMs != 0L) {
                throw new IllegalArgumentException("reference video is required for EOF coverage");
            }

            JSONArray cameras = new JSONArray();
            boolean allOk = true;
            for (String id : new String[] {"0", "1"}) {
                JSONObject camera = record(id, reference, recordMs);
                cameras.put(camera);
                allOk &= camera.getBoolean("ok");
            }
            report.put("probe", "media-recorder-codec");
            report.put("cameras", cameras);
            report.put("ok", allOk);
        } catch (Throwable error) {
            report = ProbeIo.failure("media-recorder-codec", error);
        }
        ProbeIo.write(this, "recorder.json", report);
        runOnUiThread(() -> {
            callbacks.quitSafely();
            finish();
        });
    }

    // A DEFAULT video surface uses MONOTONIC, whereas capture results
    // advertise REALTIME. Select SENSOR before any buffer is queued so the
    // writer model receives the same clock as SENSOR_TIMESTAMP, without
    // estimating a clock offset from encoded timestamps or image content.
    static CameraCaptureSession configureSensorClock(CameraDevice device,
            Surface preview, Surface recorder, Handler handler) throws Exception {
        OutputConfiguration previewOutput = new OutputConfiguration(preview);
        OutputConfiguration recorderOutput = new OutputConfiguration(recorder);
        previewOutput.setTimestampBase(OutputConfiguration.TIMESTAMP_BASE_SENSOR);
        recorderOutput.setTimestampBase(OutputConfiguration.TIMESTAMP_BASE_SENSOR);
        CountDownLatch terminal = new CountDownLatch(1);
        AtomicReference<CameraCaptureSession> configured = new AtomicReference<>();
        device.createCaptureSessionByOutputConfigurations(
                Arrays.asList(previewOutput, recorderOutput),
                new CameraCaptureSession.StateCallback() {
            @Override public void onConfigured(CameraCaptureSession session) {
                configured.set(session);
                terminal.countDown();
            }
            @Override public void onConfigureFailed(CameraCaptureSession session) {
                terminal.countDown();
            }
        }, handler);
        if (!terminal.await(CameraSupport.TIMEOUT_SECONDS, TimeUnit.SECONDS)
                || configured.get() == null) {
            throw new IllegalStateException("configure timeout");
        }
        return configured.get();
    }

    private JSONObject record(String id, ReferenceVideo reference, long recordMs) throws Exception {
        File output = new File(getExternalFilesDir(null), "recording-" + id + ".mp4");
        if (output.exists() && !output.delete()) {
            throw new IllegalStateException("prior recording unavailable");
        }
        MediaRecorder recorder = new MediaRecorder();
        CameraDevice device = null;
        CameraCaptureSession session = null;
        boolean started = false;
        AtomicInteger privateFrames = new AtomicInteger();
        AtomicLong firstPrivateTimestamp = new AtomicLong(-1L);
        AtomicLong lastPrivateTimestamp = new AtomicLong(-1L);
        AtomicBoolean privateMonotonic = new AtomicBoolean(true);
        AtomicBoolean privateFailure = new AtomicBoolean(false);
        AtomicInteger captureResults = new AtomicInteger();
        TimestampLog sensorTimestamps = new TimestampLog();
        long recorderStartBeforeNs = -1L;
        long recorderStartAfterNs = -1L;
        try (CameraSupport.FrameReader preview = new CameraSupport.FrameReader(
                WIDTH, HEIGHT, ImageFormat.PRIVATE, 8, handler)) {
            preview.reader.setOnImageAvailableListener(reader -> {
                try (Image image = reader.acquireNextImage()) {
                    if (image == null || image.getTimestamp() <= 0L) {
                        privateFailure.set(true);
                        return;
                    }
                    HardwareBuffer buffer = image.getHardwareBuffer();
                    if (buffer == null) {
                        privateFailure.set(true);
                        return;
                    }
                    try {
                        if (buffer.getWidth() != WIDTH || buffer.getHeight() != HEIGHT
                                || buffer.getLayers() < 1) {
                            privateFailure.set(true);
                            return;
                        }
                    } finally {
                        buffer.close();
                    }
                    long timestamp = image.getTimestamp();
                    long prior = lastPrivateTimestamp.getAndSet(timestamp);
                    if (prior >= timestamp) privateMonotonic.set(false);
                    firstPrivateTimestamp.compareAndSet(-1L, timestamp);
                    privateFrames.incrementAndGet();
                } catch (Throwable ignored) {
                    privateFailure.set(true);
                }
            }, handler);

            recorder.setVideoSource(MediaRecorder.VideoSource.SURFACE);
            recorder.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4);
            recorder.setVideoEncoder(MediaRecorder.VideoEncoder.H264);
            recorder.setVideoSize(WIDTH, HEIGHT);
            recorder.setVideoFrameRate(30);
            recorder.setVideoEncodingBitRate(1_000_000);
            recorder.setOutputFile(output.getAbsolutePath());
            recorder.prepare();
            Surface recorderSurface = recorder.getSurface();

            CameraManager manager = getSystemService(CameraManager.class);
            Integer sensorTimestampSource = manager.getCameraCharacteristics(id).get(
                    CameraCharacteristics.SENSOR_INFO_TIMESTAMP_SOURCE);
            if (sensorTimestampSource == null || sensorTimestampSource
                    != CameraCharacteristics.SENSOR_INFO_TIMESTAMP_SOURCE_REALTIME) {
                throw new IllegalStateException("sensor clock is not elapsed realtime");
            }
            device = CameraSupport.open(manager, id, handler);
            session = configureSensorClock(device, preview.surface(), recorderSurface, handler);
            CaptureRequest.Builder request = device.createCaptureRequest(CameraDevice.TEMPLATE_RECORD);
            request.addTarget(preview.surface());
            request.addTarget(recorderSurface);
            final Object recordingRequestTag = new Object();
            request.setTag(recordingRequestTag);
            CountDownLatch captureStarted = new CountDownLatch(4);
            CountDownLatch sequenceCompleted = new CountDownLatch(1);
            AtomicInteger recordingSequenceId = new AtomicInteger(-1);
            recorderStartBeforeNs = SystemClock.elapsedRealtimeNanos();
            recorder.start();
            recorderStartAfterNs = SystemClock.elapsedRealtimeNanos();
            started = true;
            long firstRequestSubmissionNs = SystemClock.elapsedRealtimeNanos();
            recordingSequenceId.set(session.setRepeatingRequest(request.build(), new CameraCaptureSession.CaptureCallback() {
                @Override public void onCaptureCompleted(CameraCaptureSession value,
                        CaptureRequest captureRequest,
                        android.hardware.camera2.TotalCaptureResult result) {
                    if (captureRequest.getTag() != recordingRequestTag) {
                        sensorTimestamps.invalid = true;
                        return;
                    }
                    sensorTimestamps.add(result.get(CaptureResult.SENSOR_TIMESTAMP), result.getFrameNumber());
                    captureResults.incrementAndGet();
                    captureStarted.countDown();
                }
                @Override public void onCaptureSequenceCompleted(CameraCaptureSession value,
                        int sequenceId, long frameNumber) {
                    if (sequenceId == recordingSequenceId.get()) {
                        sensorTimestamps.sequenceLastFrame = frameNumber;
                        sequenceCompleted.countDown();
                    } else {
                        sensorTimestamps.invalid = true;
                    }
                }
                @Override public void onCaptureSequenceAborted(CameraCaptureSession value,
                        int sequenceId) {
                    sensorTimestamps.invalid = true;
                    sequenceCompleted.countDown();
                }
                @Override public void onCaptureFailed(CameraCaptureSession value,
                        CaptureRequest captureRequest, android.hardware.camera2.CaptureFailure failure) {
                    sensorTimestamps.invalid = true;
                }
                @Override public void onCaptureBufferLost(CameraCaptureSession value,
                        CaptureRequest captureRequest, Surface target, long frameNumber) {
                    if (target == recorderSurface) sensorTimestamps.invalid = true;
                }
            }, handler));
            if (!captureStarted.await(10, TimeUnit.SECONDS)) {
                throw new IllegalStateException("record capture timeout");
            }
            Thread.sleep(recordMs);
            session.stopRepeating();
            boolean sequenceDrained = sequenceCompleted.await(10, TimeUnit.SECONDS);
            if (!sequenceDrained) sensorTimestamps.invalid = true;
            recorder.stop();
            started = false;
            session.abortCaptures();

            int minimumPrivateFrames = reference == null ? 4
                    : (int) Math.max(4L, recordMs / 250L);
            boolean privateProgressed = !privateFailure.get() && privateMonotonic.get()
                    && privateFrames.get() >= minimumPrivateFrames
                    && firstPrivateTimestamp.get() > 0L
                    && lastPrivateTimestamp.get() > firstPrivateTimestamp.get();
            if (!output.isFile() || output.length() <= 0L || !privateProgressed) {
                throw new IllegalStateException("recording outputs unavailable");
            }

            long[] targetOffsetsMs;
            if (reference == null) {
                targetOffsetsMs = new long[] {0L};
            } else {
                targetOffsetsMs = RecorderProgress.targetOffsets(
                        reference.startMs, reference.advanceMs, reference.durationMs);
            }
            DecodedVideo decoded = decodeRecorded(output, targetOffsetsMs);
            int minimumEncoderFrames = reference == null ? targetOffsetsMs.length
                    : (int) Math.max(4L,
                            (reference.durationMs + reference.advanceMs) / 200L);
            boolean encoderProgressed = decoded.samples.length == targetOffsetsMs.length
                    && decoded.outputFrames >= minimumEncoderFrames
                    && decoded.timestampsMonotonic;
            boolean contentMatched = true;
            boolean loopMatched = true;
            double maximumContentDelta = 0.0;
            JSONObject timing = new JSONObject();
            JSONArray comparisons = new JSONArray();
            boolean contentCompared = reference == null;
            timing.put("recordingTimestampContractVersionCount", 1);
            timing.put("recorderTimestampBaseCount", OutputConfiguration.TIMESTAMP_BASE_SENSOR);
            timing.put("sensorTimestampSourceCount", sensorTimestampSource);
            timing.put("recorderStartBeforeNanoseconds", recorderStartBeforeNs);
            timing.put("recorderStartAfterNanoseconds", recorderStartAfterNs);
            timing.put("firstRequestSubmissionNanoseconds", firstRequestSubmissionNs);
            timing.put("captureSequenceDrained", sequenceDrained);
            timing.put("sensorFirstFrameCount", sensorTimestamps.firstFrame);
            timing.put("sensorLastFrameCount", sensorTimestamps.lastFrame);
            timing.put("sequenceLastFrameCount", sensorTimestamps.sequenceLastFrame);
            timing.put("firstPrivateNanoseconds", firstPrivateTimestamp.get());
            timing.put("lastPrivateNanoseconds", lastPrivateTimestamp.get());
            timing.put("selectedEncodedMicroseconds", new JSONArray(decoded.selectedPtsUs));
            timing.put("actualOffsetsMilliseconds", new JSONArray(decoded.actualOffsetsMs));
            timing.put("timestampAlignmentVerified", reference == null);
            timing.put("progressSelectionVersionCount", reference == null ? 0 : RecorderProgress.VERSION);
            timing.put("referenceProgressAvailable", false);
            if (reference != null) {
                long[] sensors = sensorTimestamps.snapshot();
                timing.put("sensorTimestampCount", sensors.length);
                timing.put("encodedTimestampCount", decoded.encodedPtsUs.length);
                timing.put("firstEncodedKeyFrame", decoded.firstEncodedSync);
                timing.put("firstEncodedPresentationMicroseconds", decoded.encodedPtsUs[0]);
                timing.put("lastEncodedPresentationMicroseconds",
                        decoded.encodedPtsUs[decoded.encodedPtsUs.length - 1]);
                timing.put("sourceDurationMicroseconds", reference.durationUs);
                timing.put("firstSourcePresentationMicroseconds", reference.ptsUs[0]);
                timing.put("lastSourcePresentationMicroseconds", reference.ptsUs[reference.ptsUs.length - 1]);
                timing.put("sensorPrefixNanoseconds", new JSONArray(
                        Arrays.copyOf(sensors, Math.min(256, sensors.length))));
                timing.put("encodedPrefixMicroseconds", new JSONArray(
                        Arrays.copyOf(decoded.encodedPtsUs, Math.min(256, decoded.encodedPtsUs.length))));
                if (sensors.length > 0) {
                    timing.put("sensorOriginNanoseconds", sensors[0]);
                    timing.put("lastSensorNanoseconds", sensors[sensors.length - 1]);
                }
                try {
                    if (sensorTimestamps.invalid || !sequenceDrained || !decoded.firstEncodedSync
                            || sensorTimestamps.sequenceLastFrame != sensorTimestamps.lastFrame) {
                        throw new RecorderTimeline.Failure(1);
                    }
                    long timeScale = RecorderTimeline.videoTimeScale(output);
                    long quantumNs = RecorderTimeline.quantizationNanoseconds(timeScale);
                    timing.put("videoTimescaleCount", timeScale);
                    timing.put("timestampQuantizationNanoseconds", quantumNs);
                    RecorderTimeline.Alignment alignment = RecorderTimeline.align(
                            sensors, decoded.encodedPtsUs, recorderStartBeforeNs, quantumNs,
                            recorderStartAfterNs, firstRequestSubmissionNs, timeScale);
                    timing.put("timestampAlignmentVerified", true);
                    timing.put("completeNoDropPhysicalAnchor", alignment.completeNoDropAnchor);
                    timing.put("droppedEncoderFrameCount", sensors.length - decoded.encodedPtsUs.length);
                    timing.put("matchedFirstSensorFrameCount", alignment.indices[0]);
                    timing.put("maximumTimestampResidualNanoseconds", alignment.maximumResidualNs);
                    timing.put("writerModelVersionCount", alignment.writerModelVersion);
                    timing.put("writerCoalescedFrameCount", alignment.writerCoalescedFrameCount);
                    timing.put("maximumRawTimestampResidualNanoseconds", alignment.rawMaximumResidualNs);
                    timing.put("encoderStartDelayNanoseconds",
                            sensors[alignment.indices[0]] - sensors[0]);
                    Integer sensorOrientation = manager.getCameraCharacteristics(id).get(
                            CameraCharacteristics.SENSOR_ORIENTATION);
                    int referenceRotation = sensorOrientation == null
                            ? 0 : (360 - sensorOrientation) % 360;
                    byte[][] expectedSamples = new byte[decoded.samples.length][];
                    long[] cycles = new long[decoded.samples.length];
                    for (int index = 0; index < decoded.samples.length; ++index) {
                        int encodedIndex = decoded.selectedEncodedIndices[index];
                        long sensorNs = sensors[alignment.indices[encodedIndex]];
                        long elapsedUs = (sensorNs - sensors[0]) / 1000L;
                        long phaseUs = elapsedUs % reference.durationUs;
                        int sourceIndex = RecorderTimeline.frameIndex(reference.ptsUs, phaseUs);
                        cycles[index] = elapsedUs / reference.durationUs;
                        expectedSamples[index] = reference.sampleIndex(sourceIndex, referenceRotation);
                        double delta = CameraSupport.meanDelta(
                                decoded.samples[index].sample, expectedSamples[index]);
                        maximumContentDelta = Math.max(maximumContentDelta, delta);
                        JSONObject comparison = new JSONObject();
                        comparison.put("encodedPresentationMicroseconds", decoded.selectedPtsUs[index]);
                        comparison.put("actualOffsetMilliseconds", decoded.actualOffsetsMs[index]);
                        comparison.put("sensorTimestampNanoseconds", sensorNs);
                        comparison.put("sourcePhaseMicroseconds", phaseUs);
                        comparison.put("sourceFrameIndexCount", sourceIndex);
                        comparison.put("sourcePresentationMicroseconds", reference.ptsUs[sourceIndex]);
                        comparison.put("completedCyclesCount", cycles[index]);
                        comparison.put("contentDelta", delta);
                        comparisons.put(comparison);
                    }
                    // Preserve the original endpoint telemetry. It no longer
                    // decides whether a moving reference's chosen endpoints alias.
                    RecorderProgress.Selection selected = RecorderProgress.select(expectedSamples);
                    double sourceAdvanceDelta = CameraSupport.meanDelta(
                            expectedSamples[0], expectedSamples[3]);
                    double wrapSourceAdvanceDelta = CameraSupport.meanDelta(
                            expectedSamples[4], expectedSamples[7]);
                    timing.put("sourceAdvanceDelta", sourceAdvanceDelta);
                    timing.put("wrapSourceAdvanceDelta", wrapSourceAdvanceDelta);
                    timing.put("endpointProgressUsedForAcceptance", false);
                    boolean crossedOneLoop = true;
                    boolean wrappedContentMatched = true;
                    byte[][] recordedSamples = new byte[decoded.samples.length][];
                    for (int index = 0; index < decoded.samples.length; ++index) {
                        recordedSamples[index] = decoded.samples[index].sample;
                    }
                    for (int index = 0; index < RecorderProgress.PER_CYCLE; ++index) {
                        crossedOneLoop &= cycles[index + RecorderProgress.PER_CYCLE] == cycles[index] + 1L;
                        wrappedContentMatched &= comparisons.getJSONObject(index + RecorderProgress.PER_CYCLE)
                                .getDouble("contentDelta") <= CONTENT_DELTA_LIMIT;
                    }
                    double earlyDelta = RecorderProgress.earlyDelta(selected, recordedSamples);
                    double loopDelta = RecorderProgress.loopDelta(selected, recordedSamples);
                    JSONObject progress = new JSONObject();
                    progress.put("selectionAlgorithmVersionCount", RecorderProgress.VERSION);
                    progress.put("sourceOnlyPairSelection", true);
                    progress.put("sampleCount", expectedSamples.length);
                    progress.put("samplesPerCycleCount", RecorderProgress.PER_CYCLE);
                    progress.put("candidatePairCount", 6);
                    progress.put("firstSampleIndexCount", selected.first);
                    progress.put("secondSampleIndexCount", selected.second);
                    progress.put("referenceDelta", selected.earlyReferenceDelta);
                    progress.put("loopReferenceDelta", selected.loopReferenceDelta);
                    progress.put("earlyDelta", earlyDelta);
                    progress.put("loopDelta", loopDelta);
                    timing.put("progressCriterion", progress);
                    timing.put("referenceProgressAvailable", true);
                    timing.put("crossedOneLoop", crossedOneLoop);
                    contentMatched = RecorderProgress.referenceMotion(selected)
                            && maximumContentDelta <= CONTENT_DELTA_LIMIT;
                    loopMatched = crossedOneLoop && wrappedContentMatched
                            && earlyDelta >= 4.0 && loopDelta >= 4.0;
                    contentCompared = true;
                } catch (RecorderProgress.Failure error) {
                    timing.put("referenceProgressFailureCount", error.code);
                    timing.put("referenceProgressAvailable", false);
                    contentMatched = false;
                    loopMatched = false;
                } catch (RecorderTimeline.Failure error) {
                    // Timestamp evidence is mandatory. Never choose an origin using image similarity.
                    timing.put("timestampAlignmentVerified", false);
                    timing.put("timestampAlignmentFailureCount", error.code);
                    timing.put("timestampAlignmentAmbiguous", error.code == 4);
                    contentMatched = false;
                    loopMatched = false;
                }
            }
            boolean notTruncated = reference == null
                    || (decoded.durationMs >= recordMs - 1500L
                            && decoded.actualOffsetsMs[decoded.actualOffsetsMs.length - 1]
                                    >= reference.durationMs + reference.advanceMs - 250L);
            JSONObject result = new JSONObject();
            result.put("id", id);
            result.put("privatePreview", privateProgressed);
            result.put("privateFrames", privateFrames.get());
            result.put("privateProgressed", privateProgressed);
            result.put("captureResults", captureResults.get());
            result.put("recordingNonempty", output.length() > 0L);
            result.put("videoTrack", decoded.videoTrack);
            result.put("codecFrames", decoded.outputFrames);
            result.put("encoderProgressed", encoderProgressed);
            result.put("contentMatched", contentMatched);
            result.put("maximumContentDelta", maximumContentDelta);
            result.put("contentCompared", contentCompared);
            result.put("recordingTiming", timing);
            result.put("contentComparisons", comparisons);
            result.put("loopMatched", loopMatched);
            result.put("notTruncated", notTruncated);
            result.put("ok", privateProgressed && result.getBoolean("recordingNonempty")
                    && decoded.videoTrack && encoderProgressed && contentMatched
                    && loopMatched && notTruncated);
            return result;
        } finally {
            if (started) {
                try { recorder.stop(); } catch (Throwable ignored) {}
            }
            if (session != null) session.close();
            if (device != null) device.close();
            recorder.release();
            output.delete();
        }
    }

    private DecodedVideo decodeRecorded(File input, long[] targetOffsetsMs) throws Exception {
        MediaExtractor extractor = new MediaExtractor();
        MediaCodec codec = null;
        try (CameraSupport.FrameReader output = new CameraSupport.FrameReader(
                WIDTH, HEIGHT, ImageFormat.YUV_420_888, 8, handler)) {
            extractor.setDataSource(input.getAbsolutePath());
            int track = -1;
            MediaFormat format = null;
            for (int index = 0; index < extractor.getTrackCount(); ++index) {
                MediaFormat candidate = extractor.getTrackFormat(index);
                String candidateMime = candidate.getString(MediaFormat.KEY_MIME);
                if (candidateMime != null && candidateMime.startsWith("video/")) {
                    track = index;
                    format = candidate;
                    break;
                }
            }
            if (track < 0 || format == null) throw new IllegalStateException("video track missing");
            extractor.selectTrack(track);
            long firstPtsUs = extractor.getSampleTime();
            if (firstPtsUs < 0L) throw new IllegalStateException("video samples missing");
            long durationUs = format.containsKey(MediaFormat.KEY_DURATION)
                    ? format.getLong(MediaFormat.KEY_DURATION) : 0L;
            boolean firstEncodedSync = (extractor.getSampleFlags() & MediaExtractor.SAMPLE_FLAG_SYNC) != 0;
            ArrayList<Long> allEncodedTimes = new ArrayList<>();
            while (extractor.getSampleTime() >= 0L) {
                if (allEncodedTimes.size() >= RecorderTimeline.MAXIMUM_FRAMES) {
                    throw new IllegalStateException("encoded track exceeded bound");
                }
                allEncodedTimes.add(extractor.getSampleTime());
                if (!extractor.advance()) break;
            }
            long[] allEncodedPtsUs = new long[allEncodedTimes.size()];
            for (int index = 0; index < allEncodedPtsUs.length; ++index) {
                allEncodedPtsUs[index] = allEncodedTimes.get(index);
            }
            RecorderTimeline.increasing(allEncodedPtsUs, 1);
            extractor.seekTo(firstPtsUs, MediaExtractor.SEEK_TO_PREVIOUS_SYNC);
            String mime = format.getString(MediaFormat.KEY_MIME);
            if (mime == null) throw new IllegalStateException("video mime missing");
            codec = MediaCodec.createDecoderByType(mime);
            codec.configure(format, output.surface(), null, 0);
            codec.start();

            CameraSupport.Frame[] samples = new CameraSupport.Frame[targetOffsetsMs.length];
            long[] actualOffsetsMs = new long[targetOffsetsMs.length];
            long[] selectedPtsUs = new long[targetOffsetsMs.length];
            int[] selectedEncodedIndices = new int[targetOffsetsMs.length];
            ArrayList<Long> encodedTimes = new ArrayList<>();
            MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
            boolean inputEnded = false;
            boolean outputEnded = false;
            boolean timestampsMonotonic = true;
            long priorPtsUs = -1L;
            int nextTarget = 0;
            int outputFrames = 0;
            long decodeBudgetMs = Math.max(30000L,
                    Math.min(120000L, durationUs > 0L ? durationUs / 1000L * 2L : 30000L));
            long deadline = SystemClock.elapsedRealtime() + decodeBudgetMs;
            while (SystemClock.elapsedRealtime() < deadline && !outputEnded
                    && nextTarget < targetOffsetsMs.length) {
                if (!inputEnded) {
                    int inputIndex = codec.dequeueInputBuffer(10000L);
                    if (inputIndex >= 0) {
                        ByteBuffer buffer = codec.getInputBuffer(inputIndex);
                        if (buffer == null) throw new IllegalStateException("codec buffer missing");
                        int size = extractor.readSampleData(buffer, 0);
                        if (size < 0) {
                            codec.queueInputBuffer(inputIndex, 0, 0, 0L,
                                    MediaCodec.BUFFER_FLAG_END_OF_STREAM);
                            inputEnded = true;
                        } else {
                            codec.queueInputBuffer(inputIndex, 0, size,
                                    extractor.getSampleTime(), extractor.getSampleFlags());
                            extractor.advance();
                        }
                    }
                }
                int outputIndex = codec.dequeueOutputBuffer(info, 10000L);
                if (outputIndex >= 0) {
                    boolean frame = info.size > 0;
                    boolean render = false;
                    if (frame) {
                        timestampsMonotonic &= priorPtsUs < 0L || info.presentationTimeUs > priorPtsUs;
                        priorPtsUs = info.presentationTimeUs;
                        if (encodedTimes.size() >= RecorderTimeline.MAXIMUM_FRAMES) {
                            throw new IllegalStateException("encoded timestamp table exceeded bound");
                        }
                        encodedTimes.add(info.presentationTimeUs);
                        ++outputFrames;
                        long targetUs = firstPtsUs + targetOffsetsMs[nextTarget] * 1000L;
                        render = info.presentationTimeUs >= targetUs;
                    }
                    if (render) output.clear();
                    codec.releaseOutputBuffer(outputIndex, render);
                    if (render) {
                        CameraSupport.Frame decoded = output.take();
                        if (decoded.bytes <= 0 || decoded.sample.length != 16 * 12 * 3) {
                            throw new IllegalStateException("decoded frame unavailable");
                        }
                        samples[nextTarget] = decoded;
                        selectedPtsUs[nextTarget] = info.presentationTimeUs;
                        selectedEncodedIndices[nextTarget] = RecorderTimeline.lowerBound(
                                allEncodedPtsUs, info.presentationTimeUs);
                        if (selectedEncodedIndices[nextTarget] >= allEncodedPtsUs.length
                                || allEncodedPtsUs[selectedEncodedIndices[nextTarget]] != info.presentationTimeUs) {
                            throw new IllegalStateException("decoded PTS missing from encoded track");
                        }
                        actualOffsetsMs[nextTarget] =
                                Math.max(0L, (info.presentationTimeUs - firstPtsUs) / 1000L);
                        ++nextTarget;
                    }
                    outputEnded = (info.flags & MediaCodec.BUFFER_FLAG_END_OF_STREAM) != 0;
                }
            }
            if (nextTarget != targetOffsetsMs.length) {
                throw new IllegalStateException("recorded video ended before target frames");
            }
            long[] encodedPtsUs = new long[encodedTimes.size()];
            for (int index = 0; index < encodedPtsUs.length; ++index) {
                encodedPtsUs[index] = encodedTimes.get(index);
            }
            return new DecodedVideo(true, Math.max(0L, durationUs / 1000L), outputFrames,
                    timestampsMonotonic, samples, actualOffsetsMs, allEncodedPtsUs,
                    selectedPtsUs, selectedEncodedIndices, firstEncodedSync);
        } finally {
            if (codec != null) {
                try { codec.stop(); } catch (Throwable ignored) {}
                codec.release();
            }
            extractor.release();
        }
    }

    private static final class DecodedVideo {
        final boolean videoTrack;
        final long durationMs;
        final int outputFrames;
        final boolean timestampsMonotonic;
        final CameraSupport.Frame[] samples;
        final long[] actualOffsetsMs;
        final long[] encodedPtsUs;
        final long[] selectedPtsUs;
        final int[] selectedEncodedIndices;
        final boolean firstEncodedSync;

        DecodedVideo(boolean videoTrack, long durationMs, int outputFrames,
                boolean timestampsMonotonic, CameraSupport.Frame[] samples,
                long[] actualOffsetsMs, long[] encodedPtsUs, long[] selectedPtsUs,
                int[] selectedEncodedIndices, boolean firstEncodedSync) {
            this.videoTrack = videoTrack;
            this.durationMs = durationMs;
            this.outputFrames = outputFrames;
            this.timestampsMonotonic = timestampsMonotonic;
            this.samples = samples;
            this.actualOffsetsMs = actualOffsetsMs;
            this.encodedPtsUs = encodedPtsUs;
            this.selectedPtsUs = selectedPtsUs;
            this.selectedEncodedIndices = selectedEncodedIndices;
            this.firstEncodedSync = firstEncodedSync;
        }
    }

    // RecorderV4: a coupled pair is selected ONLY from exact reference frames.
    static final class RecorderProgress {
        static final int VERSION = 1;
        static final int PER_CYCLE = 4;
        static final int SAMPLE_BYTES = 16 * 12 * 3;
        static final class Failure extends IllegalStateException {
            final int code;
            Failure(int code) { super("recording reference progress unavailable"); this.code = code; }
        }
        static final class Selection {
            final int first;
            final int second;
            final double earlyReferenceDelta;
            final double loopReferenceDelta;
            Selection(int first, int second, double earlyReferenceDelta, double loopReferenceDelta) {
                this.first = first;
                this.second = second;
                this.earlyReferenceDelta = earlyReferenceDelta;
                this.loopReferenceDelta = loopReferenceDelta;
            }
        }
        static long[] targetOffsets(long startMs, long advanceMs, long durationMs) {
            if (startMs < 0L || advanceMs <= startMs || durationMs <= advanceMs) throw new Failure(1);
            try {
                long span = Math.subtractExact(advanceMs, startMs);
                if (span < 3L) throw new Failure(1);
                long firstMiddle = Math.addExact(startMs, span / 3L);
                long secondMiddle = Math.addExact(startMs, Math.multiplyExact(span, 2L) / 3L);
                long[] result = {startMs, firstMiddle, secondMiddle, advanceMs,
                        Math.addExact(durationMs, startMs), Math.addExact(durationMs, firstMiddle),
                        Math.addExact(durationMs, secondMiddle), Math.addExact(durationMs, advanceMs)};
                for (int index = 1; index < result.length; ++index) {
                    if (result[index] <= result[index - 1]) throw new Failure(1);
                }
                return result;
            } catch (ArithmeticException error) { throw new Failure(1); }
        }
        static void matrix(byte[][] samples) {
            if (samples == null || samples.length != 2 * PER_CYCLE) throw new Failure(2);
            for (byte[] sample : samples) {
                if (sample == null || sample.length != SAMPLE_BYTES) throw new Failure(2);
            }
        }
        static double delta(byte[] first, byte[] second) {
            double value = CameraSupport.meanDelta(first, second);
            if (Double.isNaN(value) || Double.isInfinite(value) || value < 0.0) throw new Failure(2);
            return value;
        }
        static Selection select(byte[][] references) {
            matrix(references);
            Selection selected = null;
            double best = -1.0;
            // Strict improvement preserves lexicographic ties. Captured frames
            // and their scores are not inputs to this selection.
            for (int first = 0; first < PER_CYCLE; ++first) {
                for (int second = first + 1; second < PER_CYCLE; ++second) {
                    double early = delta(references[first], references[second]);
                    double loop = delta(references[first + PER_CYCLE], references[second + PER_CYCLE]);
                    double coupled = Math.min(early, loop);
                    if (coupled > best) {
                        best = coupled;
                        selected = new Selection(first, second, early, loop);
                    }
                }
            }
            if (selected == null) throw new Failure(2);
            return selected;
        }
        static boolean referenceMotion(Selection selected) {
            return selected.earlyReferenceDelta >= 8.0 && selected.loopReferenceDelta >= 8.0;
        }
        static double earlyDelta(Selection selected, byte[][] recorded) {
            matrix(recorded);
            return delta(recorded[selected.first], recorded[selected.second]);
        }
        static double loopDelta(Selection selected, byte[][] recorded) {
            matrix(recorded);
            return delta(recorded[selected.first + PER_CYCLE], recorded[selected.second + PER_CYCLE]);
        }
    }

    private static final class ReferenceVideo {
        final String path;
        final long durationMs;
        final long durationUs;
        final long[] ptsUs;
        final long startMs;
        final long advanceMs;

        ReferenceVideo(String path, long expectedDurationMs) throws Exception {
            File file = new File(path);
            if (!file.isFile() || file.length() <= 0L) {
                throw new IllegalArgumentException("reference video unavailable");
            }
            MediaMetadataRetriever retriever = new MediaMetadataRetriever();
            long decodedDurationMs;
            try {
                retriever.setDataSource(path);
                String duration = retriever.extractMetadata(
                        MediaMetadataRetriever.METADATA_KEY_DURATION);
                decodedDurationMs = duration == null ? 0L : Long.parseLong(duration);
            } finally {
                retriever.release();
            }
            long toleranceMs = Math.max(250L, expectedDurationMs / 100L);
            if (decodedDurationMs < 2000L
                    || Math.abs(decodedDurationMs - expectedDurationMs) > toleranceMs) {
                throw new IllegalArgumentException("reference video duration mismatch");
            }
            MediaExtractor extractor = new MediaExtractor();
            long trackDurationUs = -1L;
            TreeSet<Long> points = new TreeSet<>();
            try {
                extractor.setDataSource(path);
                for (int track = 0; track < extractor.getTrackCount(); ++track) {
                    MediaFormat format = extractor.getTrackFormat(track);
                    String mime = format.getString(MediaFormat.KEY_MIME);
                    if (mime == null || !mime.startsWith("video/")) continue;
                    trackDurationUs = format.getLong(MediaFormat.KEY_DURATION);
                    extractor.selectTrack(track);
                    for (int count = 0; ; ++count) {
                        long pts = extractor.getSampleTime();
                        if (pts < 0L) break;
                        if (count >= 100000 || pts >= trackDurationUs || !points.add(pts)) {
                            throw new IllegalArgumentException("reference PTS table invalid");
                        }
                        if (!extractor.advance()) break;
                    }
                    break;
                }
            } finally {
                extractor.release();
            }
            if (trackDurationUs <= 0L || points.size() < 2
                    || Math.abs(trackDurationUs / 1000L - decodedDurationMs) > toleranceMs) {
                throw new IllegalArgumentException("reference track duration mismatch");
            }
            durationUs = trackDurationUs;
            ptsUs = new long[points.size()];
            int pointIndex = 0;
            for (long value : points) ptsUs[pointIndex++] = value;
            this.path = path;
            durationMs = decodedDurationMs;
            startMs = Math.min(300L, durationMs / 8L);
            advanceMs = Math.min(1500L, durationMs - 300L);
            if (advanceMs <= startMs + 250L) {
                throw new IllegalArgumentException("reference video window too short");
            }
        }

        byte[] sampleIndex(int frameIndex, int rotationDegrees) throws Exception {
            MediaMetadataRetriever retriever = new MediaMetadataRetriever();
            try {
                retriever.setDataSource(path);
                Bitmap bitmap = retriever.getFrameAtIndex(frameIndex);
                if (bitmap == null) throw new IllegalStateException("reference frame unavailable");
                try {
                    return CameraSupport.transformedBitmapSample(
                            bitmap, WIDTH, HEIGHT, rotationDegrees);
                } finally {
                    bitmap.recycle();
                }
            } finally {
                retriever.release();
            }
        }
    }

    private static final class TimestampLog {
        final ArrayList<Long> values = new ArrayList<>();
        volatile boolean invalid;
        long firstFrame = -1L, lastFrame = -1L;
        volatile long sequenceLastFrame = -1L;
        synchronized void add(Long value, long frameNumber) {
            if (frameNumber < 0L || (lastFrame >= 0L && frameNumber != lastFrame + 1L)
                    || value == null || value <= 0L || values.size() >= RecorderTimeline.MAXIMUM_FRAMES
                    || (!values.isEmpty() && value <= values.get(values.size() - 1))) {
                invalid = true;
                return;
            }
            if (firstFrame < 0L) firstFrame = frameNumber;
            lastFrame = frameNumber;
            values.add(value);
        }
        synchronized long[] snapshot() {
            long[] result = new long[values.size()];
            for (int index = 0; index < result.length; ++index) result[index] = values.get(index);
            return result;
        }
    }

    // Pure timestamp/ISO-BMFF rules. No image bytes or pixel scores enter this mapping.
    static final class RecorderTimeline {
        static final int MAXIMUM_FRAMES = 20000;
        static final class Failure extends IllegalStateException {
            final int code;
            Failure(int code) { super("recording timestamp proof unavailable"); this.code = code; }
        }
        static final class Alignment {
            final int[] indices;
            final long maximumResidualNs;
            final boolean completeNoDropAnchor;
            final int writerModelVersion;
            final int writerCoalescedFrameCount;
            final long rawMaximumResidualNs;
            Alignment(int[] indices, long residual, boolean completeNoDropAnchor) {
                this(indices, residual, completeNoDropAnchor, 0, 0, residual);
            }
            Alignment(int[] indices, long residual, boolean completeNoDropAnchor,
                    int writerModelVersion, int writerCoalescedFrameCount, long rawMaximumResidualNs) {
                this.indices = indices;
                this.completeNoDropAnchor = completeNoDropAnchor;
                this.maximumResidualNs = residual;
                this.writerModelVersion = writerModelVersion;
                this.writerCoalescedFrameCount = writerCoalescedFrameCount;
                this.rawMaximumResidualNs = rawMaximumResidualNs;
            }
        }
        static void increasing(long[] values, int minimum) {
            if (values == null || values.length < minimum || values.length > MAXIMUM_FRAMES) {
                throw new Failure(1);
            }
            for (int index = 0; index < values.length; ++index) {
                if (values[index] < 0L || (index > 0 && values[index] <= values[index - 1])) {
                    throw new Failure(1);
                }
            }
        }
        static long quantizationNanoseconds(long timeScale) {
            if (timeScale < 1000L || timeScale > 1000000000L) throw new Failure(2);
            // Two endpoints: each is rounded to a track tick and converted ns -> us.
            return Math.addExact(4000L, 2L * ((1000000000L + timeScale - 1L) / timeScale));
        }
        static int lowerBound(long[] values, long value) {
            int low = 0, high = values.length;
            while (low < high) {
                int middle = (low + high) >>> 1;
                if (values[middle] < value) low = middle + 1; else high = middle;
            }
            return low;
        }
        // Android 13 MPEG4Writer.cpp, android-13.0.0_r24, lines 3858-3910.
        // The writer coalesces near-equal STTS durations, then carries its
        // adjusted timestamp into the next sample. This is not extra tolerance.
        static final class WriterTimeline {
            final long[] presentationUs;
            final int coalescedFrameCount;
            WriterTimeline(long[] presentationUs, int coalescedFrameCount) {
                this.presentationUs = presentationUs;
                this.coalescedFrameCount = coalescedFrameCount;
            }
        }
        static long coalescingDeltaUs(long previousDuration, long currentDuration, long timeScale) {
            return Math.addExact(Math.multiplyExact(
                    Math.subtractExact(previousDuration, currentDuration), 1000000L),
                    timeScale / 2L) / timeScale;
        }
        static long writerTicks(long timestampUs, long timeScale) {
            return Math.addExact(Math.multiplyExact(timestampUs, timeScale), 500000L) / 1000000L;
        }
        static WriterTimeline writerTimeline(long[] sensors, long timeScale) {
            increasing(sensors, 3);
            quantizationNanoseconds(timeScale);
            try {
                long[] presentationUs = new long[sensors.length];
                long firstUs = sensors[0] / 1000L;
                long lastTimestampUs = 0L;
                long lastDurationTicks = 0L;
                long totalTicks = 0L;
                int coalesced = 0;
                for (int index = 0; index < sensors.length; ++index) {
                    // Encoder input truncates absolute ns to us before the
                    // first-frame origin is subtracted; floor(relative ns)
                    // would be a different clock for fractional first ns.
                    long timestampUs = Math.subtractExact(sensors[index] / 1000L, firstUs);
                    long durationTicks = Math.subtractExact(writerTicks(timestampUs, timeScale),
                            writerTicks(lastTimestampUs, timeScale));
                    if (durationTicks < 0L) {
                        throw new Failure(3);
                    }
                    if (lastDurationTicks != 0L && durationTicks != lastDurationTicks) {
                        long deltaUs = coalescingDeltaUs(lastDurationTicks, durationTicks, timeScale);
                        if (deltaUs > -100L && deltaUs < 100L) {
                            durationTicks = lastDurationTicks;
                            timestampUs = Math.addExact(timestampUs, deltaUs);
                            ++coalesced;
                        }
                    }
                    if (timestampUs < 0L || (index > 0 && timestampUs <= lastTimestampUs)) {
                        throw new Failure(3);
                    }
                    totalTicks = Math.addExact(totalTicks, durationTicks);
                    presentationUs[index] = Math.multiplyExact(totalTicks, 1000000L) / timeScale;
                    if (index > 0 && presentationUs[index] <= presentationUs[index - 1]) {
                        throw new Failure(3);
                    }
                    lastTimestampUs = timestampUs;
                    lastDurationTicks = durationTicks;
                }
                return new WriterTimeline(presentationUs, coalesced);
            } catch (ArithmeticException error) {
                throw new Failure(1);
            }
        }
        static Alignment align(long[] sensors, long[] encodedUs, long startBeforeNs, long quantumNs,
                long startAfterNs, long firstSubmissionNs, long timeScale) {
            if (quantumNs != quantizationNanoseconds(timeScale)) throw new Failure(2);
            increasing(sensors, 3);
            increasing(encodedUs, 3);
            if (sensors.length != encodedUs.length) {
                // Preserve the original unique-match/drop path byte-for-byte.
                return align(sensors, encodedUs, startBeforeNs, quantumNs,
                        startAfterNs, firstSubmissionNs);
            }
            if (startBeforeNs <= 0L || quantumNs <= 0L || quantumNs > 2004000L
                    || startAfterNs < startBeforeNs || firstSubmissionNs < startAfterNs
                    || sensors[0] < firstSubmissionNs) throw new Failure(1);
            WriterTimeline model = writerTimeline(sensors, timeScale);
            try {
                int[] indices = new int[sensors.length];
                long maximumResidualNs = 0L;
                long rawMaximumResidualNs = 0L;
                for (int index = 0; index < sensors.length; ++index) {
                    long encodedRelativeNs = Math.multiplyExact(
                            Math.subtractExact(encodedUs[index], encodedUs[0]), 1000L);
                    long expectedNs = Math.multiplyExact(model.presentationUs[index], 1000L);
                    long residual = Math.abs(Math.subtractExact(encodedRelativeNs, expectedNs));
                    long rawResidual = Math.abs(Math.subtractExact(
                            Math.subtractExact(sensors[index], sensors[0]), encodedRelativeNs));
                    if (residual > quantumNs) throw new Failure(3);
                    indices[index] = index;
                    maximumResidualNs = Math.max(maximumResidualNs, residual);
                    rawMaximumResidualNs = Math.max(rawMaximumResidualNs, rawResidual);
                }
                return new Alignment(indices, maximumResidualNs, true, 1,
                        model.coalescedFrameCount, rawMaximumResidualNs);
            } catch (ArithmeticException error) {
                throw new Failure(1);
            }
        }

        static Alignment align(long[] sensors, long[] encodedUs, long startBeforeNs, long quantumNs,
                long startAfterNs, long firstSubmissionNs) {
            increasing(sensors, 3);
            increasing(encodedUs, 3);
            if (startBeforeNs <= 0L || quantumNs <= 0L || quantumNs > 2004000L) throw new Failure(1);
            if (startAfterNs < startBeforeNs || firstSubmissionNs < startAfterNs
                    || sensors[0] < firstSubmissionNs || encodedUs.length > sensors.length) {
                throw new Failure(1);
            }
            // No requests existed before start(). With a complete successful capture sequence,
            // equal full-track/sensor cardinality excludes leading or interior dropped frames.
            boolean completeNoDropAnchor = sensors.length == encodedUs.length;
            Alignment match = null;
            int operations = 0;
            int[] indices = new int[encodedUs.length];
            for (int candidate = lowerBound(sensors, startBeforeNs); candidate < (completeNoDropAnchor ? 1 : sensors.length);
                    ++candidate) {
                if (sensors.length - candidate < encodedUs.length) break;
                indices[0] = candidate;
                long maximumResidualNs = 0L;
                boolean valid = true;
                for (int sample = 1; sample < encodedUs.length; ++sample) {
                    if (++operations > 2000000) throw new Failure(5);
                    long relativeUs = Math.subtractExact(encodedUs[sample], encodedUs[0]);
                    long wantedNs = Math.addExact(sensors[candidate], Math.multiplyExact(relativeUs, 1000L));
                    long low = Math.max(0L, wantedNs - quantumNs);
                    int index = Math.max(indices[sample - 1] + 1, lowerBound(sensors, low));
                    if (index >= sensors.length || sensors[index] > wantedNs + quantumNs) {
                        valid = false;
                        break;
                    }
                    if (index + 1 < sensors.length && sensors[index + 1] <= wantedNs + quantumNs) {
                        throw new Failure(4);
                    }
                    indices[sample] = index;
                    maximumResidualNs = Math.max(maximumResidualNs, Math.abs(sensors[index] - wantedNs));
                }
                if (!valid) continue;
                if (match != null) throw new Failure(4);
                match = new Alignment(indices.clone(), maximumResidualNs, completeNoDropAnchor);
            }
            if (match == null) throw new Failure(3);
            return match;
        }
        static int frameIndex(long[] presentationUs, long phaseUs) {
            if (presentationUs == null || presentationUs.length < 1 || phaseUs < 0L) throw new Failure(1);
            int index = lowerBound(presentationUs, phaseUs);
            if (index < presentationUs.length && presentationUs[index] == phaseUs) return index;
            return Math.max(0, index - 1);
        }
        private static final class Atom {
            final long data, end;
            final int type;
            Atom(long data, long end, int type) { this.data = data; this.end = end; this.type = type; }
        }
        private static Atom atom(RandomAccessFile file, long position, long limit) throws Exception {
            if (position < 0L || limit - position < 8L) throw new Failure(2);
            file.seek(position);
            long size = Integer.toUnsignedLong(file.readInt());
            int type = file.readInt();
            long header = 8L;
            if (size == 1L) { size = file.readLong(); header = 16L; }
            if (size == 0L) size = limit - position;
            if (size < header || size > limit - position) throw new Failure(2);
            return new Atom(position + header, position + size, type);
        }
        private static long mediaTimeScale(RandomAccessFile file, Atom media, int[] count) throws Exception {
            long scale = -1L;
            boolean video = false;
            for (long position = media.data; position < media.end; ) {
                if (++count[0] > 4096) throw new Failure(2);
                Atom item = atom(file, position, media.end);
                if (item.type == 0x68646c72) { // hdlr
                    if (item.end - item.data < 12L) throw new Failure(2);
                    file.seek(item.data + 8L);
                    video = file.readInt() == 0x76696465; // vide
                } else if (item.type == 0x6d646864) { // mdhd
                    if (item.end - item.data < 16L) throw new Failure(2);
                    file.seek(item.data);
                    int version = file.readUnsignedByte();
                    if (version != 0 && version != 1) throw new Failure(2);
                    long offset = version == 0 ? 12L : 20L;
                    if (item.end - item.data < offset + 4L) throw new Failure(2);
                    file.seek(item.data + offset);
                    if (scale != -1L) throw new Failure(2);
                    scale = Integer.toUnsignedLong(file.readInt());
                }
                position = item.end;
            }
            if (!video) return -1L;
            quantizationNanoseconds(scale);
            return scale;
        }
        private static long trackTimeScale(RandomAccessFile file, Atom track, int[] count) throws Exception {
            long scale = -1L;
            for (long position = track.data; position < track.end; ) {
                if (++count[0] > 4096) throw new Failure(2);
                Atom item = atom(file, position, track.end);
                if (item.type == 0x6d646961) { // mdia
                    long observed = mediaTimeScale(file, item, count);
                    if (observed > 0L) {
                        if (scale != -1L) throw new Failure(2);
                        scale = observed;
                    }
                }
                position = item.end;
            }
            return scale;
        }
        static long videoTimeScale(File input) throws Exception {
            try (RandomAccessFile file = new RandomAccessFile(input, "r")) {
                long length = file.length();
                if (length < 8L || length > 268435456L) throw new Failure(2);
                long result = -1L;
                int[] count = {0};
                for (long position = 0L; position < length; ) {
                    if (++count[0] > 4096) throw new Failure(2);
                    Atom top = atom(file, position, length);
                    if (top.type == 0x6d6f6f76) { // moov
                        for (long inner = top.data; inner < top.end; ) {
                            if (++count[0] > 4096) throw new Failure(2);
                            Atom item = atom(file, inner, top.end);
                            if (item.type == 0x7472616b) { // trak
                                long scale = trackTimeScale(file, item, count);
                                if (scale > 0L) {
                                    if (result != -1L) throw new Failure(2);
                                    result = scale;
                                }
                            }
                            inner = item.end;
                        }
                    }
                    position = top.end;
                }
                if (result < 0L) throw new Failure(2);
                return result;
            }
        }
    }

}
