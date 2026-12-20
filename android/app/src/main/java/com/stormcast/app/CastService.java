package com.stormcast.app;

import android.Manifest;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.hardware.display.DisplayManager;
import android.hardware.display.VirtualDisplay;
import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioManager;
import android.media.AudioPlaybackCaptureConfiguration;
import android.media.AudioRecord;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaCodecList;
import android.media.MediaFormat;
import android.media.projection.MediaProjection;
import android.media.projection.MediaProjectionManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.PowerManager;
import android.util.DisplayMetrics;
import android.view.Display;
import android.view.Surface;

import java.io.BufferedOutputStream;
import java.io.DataOutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.util.Iterator;
import java.util.concurrent.LinkedBlockingDeque;
import java.util.concurrent.TimeUnit;

/** Captures the screen (+ playing audio), encodes it with the hardware encoder and streams it to a receiver. */
public class CastService extends Service {

    public static final String ACTION_STOP = "com.stormcast.app.STOP";
    public static final String EXTRA_RESULT = "result", EXTRA_DATA = "data", EXTRA_HOST = "host", EXTRA_PORT = "port",
            EXTRA_TARGET = "target", EXTRA_BOX = "box", EXTRA_FPS = "fps", EXTRA_MBPS = "mbps",
            EXTRA_HEVC = "hevc", EXTRA_AUDIO = "audio", EXTRA_MUTE = "muteLocal";

    public interface Listener { void onCastState(boolean running, String text); }

    private static volatile Listener listener;
    private static volatile boolean running;
    private static volatile String stateText = "";

    public static void setListener(Listener l) {
        listener = l;
        if (l != null) l.onCastState(running, stateText);
    }

    public static boolean isRunning() { return running; }

    private static void publish(boolean run, String text) {
        running = run;
        stateText = text;
        Listener l = listener;
        if (l != null) l.onCastState(run, text);
    }

    private static final class Pkt {
        final int type, flags; final long pts; final byte[] prefix, data;
        Pkt(int type, int flags, long pts, byte[] prefix, byte[] data) {
            this.type = type; this.flags = flags; this.pts = pts; this.prefix = prefix; this.data = data;
        }
    }

    private final LinkedBlockingDeque<Pkt> queue = new LinkedBlockingDeque<>();
    private volatile boolean stopping;
    private MediaProjection projection;
    private VirtualDisplay virtualDisplay;
    private MediaCodec videoCodec;
    private Surface inputSurface;
    private Thread videoThread, audioThread, writerThread;
    private Socket socket;
    private HandlerThread bgThread;
    private Handler bg;
    private PowerManager.WakeLock wakeLock;
    private DisplayManager.DisplayListener displayListener;

    private String mime;
    private int boxLong, boxShort, fps, bitrate, curW, curH, dpi;
    private volatile boolean waitKey;
    private boolean muteLocal;
    private volatile int savedVolume = -1;
    private volatile int videoQueued;

    @Override public IBinder onBind(Intent intent) { return null; }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent == null || ACTION_STOP.equals(intent.getAction())) {
            shutdown("Stopped.");
            return START_NOT_STICKY;
        }
        if (running) return START_NOT_STICKY;
        startInForeground(intent.getStringExtra(EXTRA_TARGET));
        publish(true, "Connecting to " + intent.getStringExtra(EXTRA_TARGET) + "…");

        int resultCode = intent.getIntExtra(EXTRA_RESULT, 0);
        Intent data = intent.getParcelableExtra(EXTRA_DATA);
        MediaProjectionManager mpm = (MediaProjectionManager) getSystemService(MEDIA_PROJECTION_SERVICE);
        projection = mpm.getMediaProjection(resultCode, data);
        if (projection == null) {
            shutdown("Screen capture permission was not given.");
            return START_NOT_STICKY;
        }
        bgThread = new HandlerThread("stormcast-bg");
        bgThread.start();
        bg = new Handler(bgThread.getLooper());
        projection.registerCallback(new MediaProjection.Callback() {
            @Override public void onStop() { shutdown("Screen sharing ended."); }
        }, bg);

        PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "stormcast:cast");
        wakeLock.acquire(6 * 60 * 60 * 1000L);

        final String host = intent.getStringExtra(EXTRA_HOST);
        final int port = intent.getIntExtra(EXTRA_PORT, Protocol.STREAM_PORT);
        final String target = intent.getStringExtra(EXTRA_TARGET);
        int box = intent.getIntExtra(EXTRA_BOX, 0);           // 0 = native, else short side (2160/1440/1080/720)
        boxShort = box;
        boxLong = box == 0 ? 0 : box * 16 / 9;
        fps = intent.getIntExtra(EXTRA_FPS, 60);
        bitrate = intent.getIntExtra(EXTRA_MBPS, 20) * 1_000_000;
        boolean wantHevc = intent.getBooleanExtra(EXTRA_HEVC, true);
        final boolean audio = intent.getBooleanExtra(EXTRA_AUDIO, true);
        muteLocal = intent.getBooleanExtra(EXTRA_MUTE, true);
        mime = wantHevc && hasEncoder(MediaFormat.MIMETYPE_VIDEO_HEVC)
                ? MediaFormat.MIMETYPE_VIDEO_HEVC : MediaFormat.MIMETYPE_VIDEO_AVC;

        new Thread(() -> {
            try {
                Socket s = new Socket();
                s.setTcpNoDelay(true);
                s.setSendBufferSize(256 * 1024);   // keep queueing in the app, where frames can be dropped
                s.connect(new InetSocketAddress(host, port), 6000);
                socket = s;
                DataOutputStream out = new DataOutputStream(new BufferedOutputStream(s.getOutputStream(), 1 << 20));
                boolean withAudio = audio && Build.VERSION.SDK_INT >= 29
                        && checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED;
                Protocol.writeHeader(out, "{\"name\":\"" + Protocol.esc(Build.MANUFACTURER + " " + Build.MODEL)
                        + "\",\"codec\":\"" + (mime.equals(MediaFormat.MIMETYPE_VIDEO_HEVC) ? "hevc" : "avc")
                        + "\",\"fps\":" + fps + ",\"audio\":" + withAudio + "}");
                writerThread = new Thread(() -> writerLoop(out), "stormcast-writer");
                writerThread.start();
                bg.post(this::startVideo);
                if (withAudio) {
                    audioThread = new Thread(this::audioLoop, "stormcast-audio");
                    audioThread.start();
                }
                publish(true, "Casting to " + target + " · " + (mime.equals(MediaFormat.MIMETYPE_VIDEO_HEVC) ? "HEVC" : "H.264")
                        + " · " + (bitrate / 1_000_000) + " Mbps" + (withAudio ? " · with sound" : " · no sound"));
            } catch (Exception e) {
                shutdown("Could not connect to " + target + ". Is StormCast open and ready to receive there?");
            }
        }, "stormcast-connect").start();
        return START_NOT_STICKY;
    }

    // ------------------------------------------------------------------ notification

    private void startInForeground(String target) {
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        if (Build.VERSION.SDK_INT >= 26)
            nm.createNotificationChannel(new NotificationChannel("cast", "Screen casting", NotificationManager.IMPORTANCE_LOW));
        PendingIntent stop = PendingIntent.getService(this, 1, new Intent(this, CastService.class).setAction(ACTION_STOP),
                PendingIntent.FLAG_IMMUTABLE);
        PendingIntent open = PendingIntent.getActivity(this, 2, new Intent(this, MainActivity.class),
                PendingIntent.FLAG_IMMUTABLE);
        Notification.Builder b = Build.VERSION.SDK_INT >= 26 ? new Notification.Builder(this, "cast") : new Notification.Builder(this);
        Notification n = b.setSmallIcon(android.R.drawable.ic_menu_upload)
                .setContentTitle("Casting your screen")
                .setContentText("To " + target)
                .setContentIntent(open)
                .setOngoing(true)
                .addAction(new Notification.Action.Builder(null, "Stop", stop).build())
                .build();
        if (Build.VERSION.SDK_INT >= 29) startForeground(7, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION);
        else startForeground(7, n);
    }

    // ------------------------------------------------------------------ video

    private static boolean hasEncoder(String mime) {
        for (MediaCodecInfo ci : new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos()) {
            if (!ci.isEncoder()) continue;
            for (String t : ci.getSupportedTypes()) if (t.equalsIgnoreCase(mime)) return true;
        }
        return false;
    }

    private int[] targetSize() {
        DisplayManager dm = (DisplayManager) getSystemService(Context.DISPLAY_SERVICE);
        Display d = dm.getDisplay(Display.DEFAULT_DISPLAY);
        DisplayMetrics m = new DisplayMetrics();
        d.getRealMetrics(m);
        dpi = m.densityDpi;
        int w = m.widthPixels, h = m.heightPixels;
        double s = 1.0;
        if (boxShort > 0) {
            int lng = Math.max(w, h), sht = Math.min(w, h);
            s = Math.min(1.0, Math.min((double) boxLong / lng, (double) boxShort / sht));
        }
        int tw = Math.max(16, (int) Math.round(w * s / 16.0) * 16);
        int th = Math.max(16, (int) Math.round(h * s / 16.0) * 16);
        // shrink until the hardware encoder accepts the size
        for (int i = 0; i < 8; i++) {
            if (sizeSupported(tw, th)) break;
            tw = Math.max(16, (int) (tw * 0.85) / 16 * 16);
            th = Math.max(16, (int) (th * 0.85) / 16 * 16);
        }
        return new int[]{tw, th};
    }

    private boolean sizeSupported(int w, int h) {
        for (MediaCodecInfo ci : new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos()) {
            if (!ci.isEncoder()) continue;
            for (String t : ci.getSupportedTypes()) {
                if (!t.equalsIgnoreCase(mime)) continue;
                try {
                    MediaCodecInfo.VideoCapabilities vc = ci.getCapabilitiesForType(t).getVideoCapabilities();
                    if (vc != null && vc.isSizeSupported(w, h)) return true;
                } catch (Exception ignored) {}
            }
        }
        return false;
    }

    /** Runs on the bg handler: (re)creates the encoder for the current screen orientation. */
    private void startVideo() {
        if (stopping) return;
        try {
            int[] sz = targetSize();
            if (videoCodec != null && sz[0] == curW && sz[1] == curH) return;
            stopVideoCodec();
            curW = sz[0];
            curH = sz[1];
            MediaFormat f = MediaFormat.createVideoFormat(mime, curW, curH);
            f.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
            f.setInteger(MediaFormat.KEY_BIT_RATE, bitrate);
            f.setInteger(MediaFormat.KEY_FRAME_RATE, fps);
            f.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 2);
            f.setLong(MediaFormat.KEY_REPEAT_PREVIOUS_FRAME_AFTER, 1_000_000L / 10);
            f.setInteger(MediaFormat.KEY_PRIORITY, 0);
            if (Build.VERSION.SDK_INT >= 30) f.setInteger(MediaFormat.KEY_LATENCY, 1);
            if (Build.VERSION.SDK_INT >= 23) f.setInteger(MediaFormat.KEY_OPERATING_RATE, fps);
            MediaCodec c = MediaCodec.createEncoderByType(mime);
            c.configure(f, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
            inputSurface = c.createInputSurface();
            c.start();
            videoCodec = c;
            if (virtualDisplay == null) {
                virtualDisplay = projection.createVirtualDisplay("StormCast", curW, curH, dpi,
                        DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR, inputSurface, null, bg);
                watchRotation();
            } else {
                virtualDisplay.resize(curW, curH, dpi);
                virtualDisplay.setSurface(inputSurface);
            }
            waitKey = false;
            final MediaCodec codec = c;
            videoThread = new Thread(() -> drainVideo(codec), "stormcast-video");
            videoThread.start();
        } catch (Exception e) {
            shutdown("The video encoder failed: " + e.getMessage());
        }
    }

    private void watchRotation() {
        DisplayManager dm = (DisplayManager) getSystemService(Context.DISPLAY_SERVICE);
        displayListener = new DisplayManager.DisplayListener() {
            @Override public void onDisplayAdded(int id) {}
            @Override public void onDisplayRemoved(int id) {}
            @Override public void onDisplayChanged(int id) {
                if (id == Display.DEFAULT_DISPLAY) bg.postDelayed(CastService.this::startVideo, 150);
            }
        };
        dm.registerDisplayListener(displayListener, bg);
    }

    private void stopVideoCodec() {
        MediaCodec c = videoCodec;
        videoCodec = null;
        if (c != null) {
            try { c.stop(); } catch (Exception ignored) {}
            try { c.release(); } catch (Exception ignored) {}
        }
        if (videoThread != null) {
            try { videoThread.join(500); } catch (InterruptedException ignored) {}
            videoThread = null;
        }
        if (inputSurface != null) { inputSurface.release(); inputSurface = null; }
    }

    private void drainVideo(MediaCodec c) {
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        final int w = curW, h = curH;
        try {
            while (!stopping && c == videoCodec) {
                int idx = c.dequeueOutputBuffer(info, 20_000);
                if (idx < 0) continue;
                ByteBuffer b = c.getOutputBuffer(idx);
                if (b != null && info.size > 0) {
                    byte[] data = new byte[info.size];
                    b.position(info.offset);
                    b.get(data);
                    if ((info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0) {
                        queue.add(new Pkt(Protocol.VIDEO_CONFIG, 0, 0, Protocol.ints(w, h), data));
                    } else {
                        boolean key = (info.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0;
                        if (videoQueued > Math.max(4, fps / 6)) {         // network is behind: drop, restart at a key frame
                            dropQueuedVideo();
                            waitKey = true;
                            requestKeyFrame(c);
                        }
                        if (waitKey && !key) {
                            // skip until the next key frame
                        } else {
                            waitKey = false;
                            videoQueued++;
                            queue.add(new Pkt(Protocol.VIDEO_FRAME, key ? 1 : 0, info.presentationTimeUs, null, data));
                        }
                    }
                }
                c.releaseOutputBuffer(idx, false);
            }
        } catch (Exception ignored) {
            // codec was stopped (rotation or shutdown)
        }
    }

    private static void requestKeyFrame(MediaCodec c) {
        try {
            Bundle p = new Bundle();
            p.putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0);
            c.setParameters(p);
        } catch (Exception ignored) {}
    }

    private void dropQueuedVideo() {
        for (Iterator<Pkt> it = queue.iterator(); it.hasNext(); ) {
            Pkt p = it.next();
            if (p.type == Protocol.VIDEO_FRAME) { it.remove(); videoQueued--; }
        }
        if (videoQueued < 0) videoQueued = 0;
    }

    // ------------------------------------------------------------------ audio

    private void audioLoop() {
        if (Build.VERSION.SDK_INT < 29) return;
        AudioRecord rec = null;
        MediaCodec aac = null;
        try {
            final int rate = 48000, ch = 2;
            AudioPlaybackCaptureConfiguration cfg = new AudioPlaybackCaptureConfiguration.Builder(projection)
                    .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
                    .addMatchingUsage(AudioAttributes.USAGE_GAME)
                    .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN)
                    .build();
            AudioFormat fmt = new AudioFormat.Builder().setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(rate).setChannelMask(AudioFormat.CHANNEL_IN_STEREO).build();
            int minBuf = AudioRecord.getMinBufferSize(rate, AudioFormat.CHANNEL_IN_STEREO, AudioFormat.ENCODING_PCM_16BIT);
            rec = new AudioRecord.Builder().setAudioFormat(fmt).setBufferSizeInBytes(Math.max(minBuf * 2, 16384))
                    .setAudioPlaybackCaptureConfig(cfg).build();
            MediaFormat af = MediaFormat.createAudioFormat(MediaFormat.MIMETYPE_AUDIO_AAC, rate, ch);
            af.setInteger(MediaFormat.KEY_AAC_PROFILE, MediaCodecInfo.CodecProfileLevel.AACObjectLC);
            af.setInteger(MediaFormat.KEY_BIT_RATE, 256_000);
            af.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 16384);
            aac = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_AUDIO_AAC);
            aac.configure(af, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
            aac.start();
            rec.startRecording();
            AudioManager am = (AudioManager) getSystemService(AUDIO_SERVICE);
            if (muteLocal) muteSpeaker(am);
            long lastMuteCheck = System.currentTimeMillis();
            byte[] pcm = new byte[4096];
            MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
            long startNs = System.nanoTime();
            while (!stopping) {
                if (muteLocal && System.currentTimeMillis() - lastMuteCheck > 700) {   // keep the phone silent
                    lastMuteCheck = System.currentTimeMillis();
                    muteSpeaker(am);
                }
                int n = rec.read(pcm, 0, pcm.length);
                if (n > 0) {
                    int in = aac.dequeueInputBuffer(10_000);
                    if (in >= 0) {
                        ByteBuffer ib = aac.getInputBuffer(in);
                        ib.clear();
                        ib.put(pcm, 0, Math.min(n, ib.remaining()));
                        aac.queueInputBuffer(in, 0, n, (System.nanoTime() - startNs) / 1000, 0);
                    }
                }
                int out;
                while ((out = aac.dequeueOutputBuffer(info, 0)) >= 0) {
                    ByteBuffer ob = aac.getOutputBuffer(out);
                    if (ob != null && info.size > 0) {
                        byte[] d = new byte[info.size];
                        ob.position(info.offset);
                        ob.get(d);
                        boolean cfgPkt = (info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0;
                        queue.add(cfgPkt ? new Pkt(Protocol.AUDIO_CONFIG, 0, 0, Protocol.ints(rate, ch), d)
                                : new Pkt(Protocol.AUDIO_FRAME, 0, info.presentationTimeUs, null, d));
                    }
                    aac.releaseOutputBuffer(out, false);
                }
            }
        } catch (Exception ignored) {
        } finally {
            if (rec != null) { try { rec.stop(); } catch (Exception ignored) {} rec.release(); }
            if (aac != null) { try { aac.stop(); } catch (Exception ignored) {} aac.release(); }
        }
    }

    /** Sound plays only on the receiver: silence this phone's media volume (restored when casting stops). */
    private void muteSpeaker(AudioManager am) {
        try {
            int v = am.getStreamVolume(AudioManager.STREAM_MUSIC);
            if (v == 0) return;
            if (savedVolume < 0) savedVolume = v;
            else savedVolume = v;                     // the user changed it meanwhile: restore that level later
            am.setStreamVolume(AudioManager.STREAM_MUSIC, 0, 0);
        } catch (Exception ignored) {}
    }

    private void restoreSpeaker() {
        int v = savedVolume;
        savedVolume = -1;
        if (v < 0) return;
        try {
            ((AudioManager) getSystemService(AUDIO_SERVICE)).setStreamVolume(AudioManager.STREAM_MUSIC, v, 0);
        } catch (Exception ignored) {}
    }

    // ------------------------------------------------------------------ network

    private void writerLoop(DataOutputStream out) {
        try {
            while (!stopping) {
                Pkt p = queue.poll(200, TimeUnit.MILLISECONDS);
                if (p == null) continue;
                if (p.type == Protocol.VIDEO_FRAME) videoQueued = Math.max(0, videoQueued - 1);
                Protocol.writePacket(out, p.type, p.flags, p.pts, p.data, 0, p.data.length, p.prefix);
                if (queue.isEmpty()) out.flush();
            }
        } catch (Exception e) {
            if (!stopping) shutdown("The receiver disconnected.");
        }
    }

    // ------------------------------------------------------------------ shutdown

    private synchronized void shutdown(String why) {
        if (stopping && !running) return;
        stopping = true;
        try { if (socket != null) socket.close(); } catch (Exception ignored) {}
        if (displayListener != null) {
            ((DisplayManager) getSystemService(Context.DISPLAY_SERVICE)).unregisterDisplayListener(displayListener);
            displayListener = null;
        }
        stopVideoCodec();
        if (virtualDisplay != null) { virtualDisplay.release(); virtualDisplay = null; }
        if (projection != null) { try { projection.stop(); } catch (Exception ignored) {} projection = null; }
        if (wakeLock != null && wakeLock.isHeld()) wakeLock.release();
        if (bgThread != null) bgThread.quitSafely();
        queue.clear();
        restoreSpeaker();
        publish(false, why);
        stopForeground(true);
        stopSelf();
    }

    @Override public void onDestroy() {
        shutdown(stateText.startsWith("Casting") ? "Stopped." : stateText);
        super.onDestroy();
    }
}
