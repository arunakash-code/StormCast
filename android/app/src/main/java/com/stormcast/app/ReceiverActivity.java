package com.stormcast.app;

import android.app.Activity;
import android.graphics.Color;
import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioTrack;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaCodecList;
import android.media.MediaFormat;
import android.os.Build;
import android.os.Bundle;
import android.provider.Settings;
import android.util.Log;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.WindowManager;
import android.graphics.drawable.GradientDrawable;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.DataInputStream;
import java.net.InetSocketAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.LinkedBlockingDeque;
import java.util.concurrent.TimeUnit;

/** Full-screen receiver: shows a phone's or PC's screen and plays its sound (use this on the TV). */
public class ReceiverActivity extends Activity implements SurfaceHolder.Callback {

    private FrameLayout root;
    private SurfaceView surfaceView;
    private TextView overlay, waitTitle;
    private LinearLayout panel;
    private volatile SurfaceHolder holder;
    private final CountDownLatch surfaceReady = new CountDownLatch(1);
    private Discovery.Responder responder;
    private ServerSocket server;
    private volatile Session current;
    private volatile boolean closing;
    private String deviceName;

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON | WindowManager.LayoutParams.FLAG_FULLSCREEN);
        root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);
        surfaceView = new SurfaceView(this);
        surfaceView.getHolder().addCallback(this);
        root.addView(surfaceView, new FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT, Gravity.CENTER));
        // waiting screen: StormCast logo, this device's name and address, over the storm colours
        float d = getResources().getDisplayMetrics().density;
        panel = new LinearLayout(this);
        panel.setOrientation(LinearLayout.VERTICAL);
        panel.setGravity(Gravity.CENTER);
        panel.setPadding((int) (32 * d), (int) (24 * d), (int) (32 * d), (int) (24 * d));
        panel.setBackground(new GradientDrawable(GradientDrawable.Orientation.TL_BR,
                new int[]{0xFF0B1020, 0xFF1A1240, 0xFF3B1D6E}));
        ImageView logo = new ImageView(this);
        logo.setImageResource(R.drawable.ic_launcher);
        panel.addView(logo, new LinearLayout.LayoutParams((int) (120 * d), (int) (120 * d)));
        waitTitle = new TextView(this);
        android.text.SpannableString nm = new android.text.SpannableString("StormCast");
        nm.setSpan(new android.text.style.ForegroundColorSpan(MainActivity.YELLOW), 5, 9, 0);
        waitTitle.setText(nm);
        waitTitle.setTextColor(Color.WHITE);
        waitTitle.setGravity(Gravity.CENTER);
        waitTitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 40);
        waitTitle.setTypeface(android.graphics.Typeface.create("sans-serif-black", android.graphics.Typeface.BOLD));
        waitTitle.setPadding(0, (int) (10 * d), 0, (int) (6 * d));
        panel.addView(waitTitle);
        overlay = new TextView(this);
        overlay.setTextColor(0xFFE0E7FF);
        overlay.setTextSize(TypedValue.COMPLEX_UNIT_SP, 20);
        overlay.setGravity(Gravity.CENTER);
        overlay.setLineSpacing(0, 1.15f);
        panel.addView(overlay);
        root.addView(panel, new FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));
        setContentView(root);
        hideSystemUi();

        String n = null;
        try { n = Settings.Global.getString(getContentResolver(), "device_name"); } catch (Exception ignored) {}
        deviceName = (n == null || n.isEmpty()) ? Build.MANUFACTURER + " " + Build.MODEL : n;
        showWaiting(null);

        boolean tv = MainActivity.isTv(this);
        int fps4k = maxDecodeFps(MediaFormat.MIMETYPE_VIDEO_HEVC, 3840, 2160);
        int fps1440 = maxDecodeFps(MediaFormat.MIMETYPE_VIDEO_HEVC, 2560, 1440);
        Log.i("StormCast", "decoder limits: 4K " + fps4k + " fps, 1440p " + fps1440 + " fps");
        responder = new Discovery.Responder(this, deviceName, tv ? "tv" : "phone", 3840, 2160,
                hasDecoder(MediaFormat.MIMETYPE_VIDEO_HEVC), fps4k, fps1440);
        responder.start();
        new Thread(this::acceptLoop, "stormcast-accept").start();
    }

    private void hideSystemUi() {
        root.setSystemUiVisibility(View.SYSTEM_UI_FLAG_FULLSCREEN | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY | View.SYSTEM_UI_FLAG_LAYOUT_STABLE);
    }

    private void showWaiting(String note) {
        runOnUiThread(() -> {
            panel.setVisibility(View.VISIBLE);
            android.text.SpannableStringBuilder t = new android.text.SpannableStringBuilder();
            if (note != null) t.append(note).append("\n\n");
            t.append("📺  Ready to receive\n\n");
            int a = t.length();
            t.append(deviceName);
            t.setSpan(new android.text.style.ForegroundColorSpan(MainActivity.YELLOW), a, t.length(), 0);
            t.setSpan(new android.text.style.RelativeSizeSpan(1.3f), a, t.length(), 0);
            t.append("\n").append(Discovery.localIp())
             .append("\n\nOn your phone or PC, open StormCast and choose this device.\nPress Back to close.");
            overlay.setText(t);
        });
    }

    /** Highest frame rate a hardware decoder claims for this size (0 = size not supported). */
    static int maxDecodeFps(String mime, int w, int h) {
        double best = 0;
        for (MediaCodecInfo ci : new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos()) {
            if (ci.isEncoder()) continue;
            for (String t : ci.getSupportedTypes()) {
                if (!t.equalsIgnoreCase(mime)) continue;
                try {
                    MediaCodecInfo.VideoCapabilities vc = ci.getCapabilitiesForType(t).getVideoCapabilities();
                    if (vc != null && vc.isSizeSupported(w, h))
                        best = Math.max(best, vc.getSupportedFrameRatesFor(w, h).getUpper());
                } catch (Exception ignored) {}
            }
        }
        return (int) best;
    }

    static boolean hasDecoder(String mime) {
        for (MediaCodecInfo ci : new MediaCodecList(MediaCodecList.REGULAR_CODECS).getCodecInfos()) {
            if (ci.isEncoder()) continue;
            for (String t : ci.getSupportedTypes()) if (t.equalsIgnoreCase(mime)) return true;
        }
        return false;
    }

    @Override public void surfaceCreated(SurfaceHolder h) { holder = h; surfaceReady.countDown(); }
    @Override public void surfaceChanged(SurfaceHolder h, int f, int w, int ht) { holder = h; }
    @Override public void surfaceDestroyed(SurfaceHolder h) { holder = null; }

    private void acceptLoop() {
        try {
            server = new ServerSocket();
            server.setReuseAddress(true);
            server.bind(new InetSocketAddress(Protocol.STREAM_PORT));
            while (!closing) {
                Socket s = server.accept();
                Session old = current;
                if (old != null) old.close();
                Session ses = new Session(s);
                current = ses;
                new Thread(ses, "stormcast-session").start();
            }
        } catch (Exception e) {
            if (!closing) showWaiting("Could not start the receiver: " + e.getMessage());
        }
    }

    /** Fits the video into the screen keeping its shape. */
    private void setVideoAspect(int w, int h) {
        runOnUiThread(() -> {
            int rw = root.getWidth(), rh = root.getHeight();
            if (rw == 0 || rh == 0) return;
            double s = Math.min((double) rw / w, (double) rh / h);
            FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams((int) (w * s), (int) (h * s), Gravity.CENTER);
            surfaceView.setLayoutParams(lp);
            panel.setVisibility(View.GONE);
        });
    }

    // ------------------------------------------------------------------ one incoming stream

    private final class Session implements Runnable {
        private final Socket socket;
        private volatile boolean done;
        private MediaCodec video, audioDec;
        private AudioTrack track;
        private Thread videoOut, audioOut;
        private String vmime;
        private int fps = 60;
        private boolean needKey = true;
        private final LinkedBlockingDeque<Object[]> vq = new LinkedBlockingDeque<>();
        private Thread decodeThread;
        private int statIn, statDec, statDrop;

        Session(Socket s) { socket = s; }

        void close() {
            done = true;
            try { socket.close(); } catch (Exception ignored) {}
        }

        @Override public void run() {
            String sender = "";
            try {
                socket.setTcpNoDelay(true);
                DataInputStream in = new DataInputStream(new BufferedInputStream(socket.getInputStream(), 1 << 20));
                JSONObject hdr = new JSONObject(Protocol.readHeader(in));
                sender = hdr.optString("name", "device");
                fps = Math.max(1, hdr.optInt("fps", 60));
                vmime = "hevc".equals(hdr.optString("codec")) ? MediaFormat.MIMETYPE_VIDEO_HEVC : MediaFormat.MIMETYPE_VIDEO_AVC;
                runOnUiThread(() -> overlay.setText("Connecting…"));
                surfaceReady.await(5, TimeUnit.SECONDS);
                byte[] buf = new byte[1 << 20];
                decodeThread = new Thread(this::decodeLoop, "stormcast-decode");
                decodeThread.start();
                while (!done) {
                    int type = in.readUnsignedByte();
                    int flags = in.readUnsignedByte();
                    long pts = in.readLong();
                    int len = in.readInt();
                    if (len < 0 || len > 64 << 20) throw new Exception("bad packet");
                    if (buf.length < len) buf = new byte[len + (len >> 2)];
                    in.readFully(buf, 0, len);
                    switch (type) {
                        case Protocol.VIDEO_CONFIG: vq.clear(); synchronized (this) { onVideoConfig(buf, len); } break;
                        case Protocol.VIDEO_FRAME: {
                            byte[] f = new byte[len];
                            System.arraycopy(buf, 0, f, 0, len);
                            vq.add(new Object[]{f, pts, (flags & 1) != 0});
                            statIn++;
                            break;
                        }
                        case Protocol.AUDIO_CONFIG: onAudioConfig(buf, len); break;
                        case Protocol.AUDIO_FRAME: onAudioFrame(buf, len, pts); break;
                        default: break;
                    }
                }
            } catch (Exception ignored) {
            } finally {
                release();
                if (current == this && !closing) showWaiting(sender.isEmpty() ? null : sender + " stopped casting.");
            }
        }

        private int readInt(byte[] b, int o) {
            return ((b[o] & 0xff) << 24) | ((b[o + 1] & 0xff) << 16) | ((b[o + 2] & 0xff) << 8) | (b[o + 3] & 0xff);
        }

        private void onVideoConfig(byte[] b, int len) throws Exception {
            int w = readInt(b, 0), h = readInt(b, 4);
            stopVideo();
            SurfaceHolder sh = holder;
            if (sh == null) throw new Exception("no surface");
            MediaFormat f = MediaFormat.createVideoFormat(vmime, w, h);
            f.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, Math.max(2 << 20, w * h));
            if (Build.VERSION.SDK_INT >= 30) f.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);
            f.setInteger(MediaFormat.KEY_PRIORITY, 0);
            f.setInteger(MediaFormat.KEY_FRAME_RATE, fps);
            if (Build.VERSION.SDK_INT >= 23) f.setInteger(MediaFormat.KEY_OPERATING_RATE, Short.MAX_VALUE); // decode flat out
            MediaCodec c = MediaCodec.createDecoderByType(vmime);
            c.configure(f, sh.getSurface(), null, 0);
            c.start();
            video = c;
            int idx = c.dequeueInputBuffer(500_000);
            if (idx >= 0) {
                ByteBuffer ib = c.getInputBuffer(idx);
                ib.clear();
                ib.put(b, 8, len - 8);
                c.queueInputBuffer(idx, 0, len - 8, 0, MediaCodec.BUFFER_FLAG_CODEC_CONFIG);
            }
            needKey = true;
            setVideoAspect(w, h);
            final MediaCodec codec = c;
            videoOut = new Thread(() -> {
                MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
                try {
                    while (!done && video == codec) {
                        int o = codec.dequeueOutputBuffer(info, 20_000);
                        if (o >= 0) codec.releaseOutputBuffer(o, System.nanoTime());   // show now = lowest delay
                    }
                } catch (Exception ignored) {}
            }, "stormcast-vout");
            videoOut.start();
        }

        /** Feeds the decoder; if frames pile up (slow Wi-Fi or decoder) it jumps to the newest key frame. */
        private void decodeLoop() {
            long lastLog = System.currentTimeMillis();
            try {
                while (!done) {
                    Object[] f = vq.poll(200, TimeUnit.MILLISECONDS);
                    if (System.currentTimeMillis() - lastLog > 2000) {
                        Log.i("StormCast", "frames in=" + statIn + " decoded=" + statDec + " dropped=" + statDrop + " queue=" + vq.size());
                        statIn = statDec = statDrop = 0;
                        lastLog = System.currentTimeMillis();
                    }
                    if (f == null) continue;
                    if (vq.size() > Math.max(8, fps / 4)) {          // > ~250 ms behind: jump ahead
                        Object[] newestKey = null;
                        for (Object[] o : vq) if ((boolean) o[2]) newestKey = o;
                        if (newestKey != null) {
                            while (vq.peekFirst() != newestKey) { vq.pollFirst(); statDrop++; }
                            statDrop++;
                            f = vq.pollFirst();
                        } else if (vq.size() > fps) {                     // > 1 s behind and no key frame yet
                            statDrop += vq.size() + 1;
                            vq.clear();
                            needKey = true;
                            continue;
                        }
                    }
                    byte[] d = (byte[]) f[0];
                    onVideoFrame(d, d.length, (long) f[1], (boolean) f[2]);
                }
            } catch (InterruptedException ignored) {}
        }

        private void onVideoFrame(byte[] b, int len, long pts, boolean key) {
            if (needKey && !key) { statDrop++; return; }
            synchronized (this) {
            MediaCodec c = video;
            if (c == null) return;
            try {
                int idx = -1;
                for (int tries = 0; tries < 10 && idx < 0 && !done; tries++) idx = c.dequeueInputBuffer(100_000);
                if (idx < 0) { needKey = true; return; }        // decoder stuck for 1 s: restart at next key frame
                ByteBuffer ib = c.getInputBuffer(idx);
                ib.clear();
                if (ib.capacity() < len) { c.queueInputBuffer(idx, 0, 0, pts, 0); needKey = true; return; }
                ib.put(b, 0, len);
                c.queueInputBuffer(idx, 0, len, pts, 0);
                needKey = false;
                statDec++;
            } catch (Exception e) {
                needKey = true;
            }
            }
        }

        private void onAudioConfig(byte[] b, int len) throws Exception {
            int rate = readInt(b, 0), ch = readInt(b, 4);
            stopAudio();
            MediaFormat f = MediaFormat.createAudioFormat(MediaFormat.MIMETYPE_AUDIO_AAC, rate, ch);
            byte[] asc = new byte[len - 8];
            System.arraycopy(b, 8, asc, 0, asc.length);
            f.setByteBuffer("csd-0", ByteBuffer.wrap(asc));
            f.setInteger(MediaFormat.KEY_IS_ADTS, 0);
            MediaCodec d = MediaCodec.createDecoderByType(MediaFormat.MIMETYPE_AUDIO_AAC);
            d.configure(f, null, null, 0);
            d.start();
            int chMask = ch == 1 ? AudioFormat.CHANNEL_OUT_MONO : AudioFormat.CHANNEL_OUT_STEREO;
            int minBuf = AudioTrack.getMinBufferSize(rate, chMask, AudioFormat.ENCODING_PCM_16BIT);
            AudioTrack.Builder tb = new AudioTrack.Builder()
                    .setAudioAttributes(new AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
                            .setContentType(AudioAttributes.CONTENT_TYPE_MOVIE).build())
                    .setAudioFormat(new AudioFormat.Builder().setSampleRate(rate).setChannelMask(chMask)
                            .setEncoding(AudioFormat.ENCODING_PCM_16BIT).build())
                    .setBufferSizeInBytes(Math.max(minBuf * 2, rate * ch * 2 / 10))
                    .setTransferMode(AudioTrack.MODE_STREAM);
            if (Build.VERSION.SDK_INT >= 26) tb.setPerformanceMode(AudioTrack.PERFORMANCE_MODE_LOW_LATENCY);
            AudioTrack t = tb.build();
            t.play();
            audioDec = d;
            track = t;
            final int bytesPerSec = rate * ch * 2;
            audioOut = new Thread(() -> {
                MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
                long written = 0;   // frames written
                byte[] pcm = new byte[16384];
                try {
                    while (!done && audioDec == d) {
                        int o = d.dequeueOutputBuffer(info, 20_000);
                        if (o < 0) continue;
                        ByteBuffer ob = d.getOutputBuffer(o);
                        if (ob != null && info.size > 0) {
                            long playing = t.getPlaybackHeadPosition() & 0xffffffffL;
                            long backlogMs = (written - playing) * 1000L / rate;
                            if (backlogMs < 250) {               // drop audio that has fallen behind the picture
                                if (pcm.length < info.size) pcm = new byte[info.size];
                                ob.position(info.offset);
                                ob.get(pcm, 0, info.size);
                                t.write(pcm, 0, info.size);
                                written += info.size / (ch * 2);
                            }
                        }
                        d.releaseOutputBuffer(o, false);
                    }
                } catch (Exception ignored) {}
            }, "stormcast-aout");
            audioOut.start();
        }

        private void onAudioFrame(byte[] b, int len, long pts) {
            MediaCodec d = audioDec;
            if (d == null) return;
            try {
                int idx = d.dequeueInputBuffer(10_000);
                if (idx < 0) return;
                ByteBuffer ib = d.getInputBuffer(idx);
                ib.clear();
                ib.put(b, 0, Math.min(len, ib.remaining()));
                d.queueInputBuffer(idx, 0, len, pts, 0);
            } catch (Exception ignored) {}
        }

        private void stopVideo() {
            MediaCodec c = video;
            video = null;
            if (videoOut != null) { try { videoOut.join(300); } catch (InterruptedException ignored) {} }
            if (c != null) { try { c.stop(); } catch (Exception ignored) {} c.release(); }
        }

        private void stopAudio() {
            MediaCodec d = audioDec;
            audioDec = null;
            if (audioOut != null) { try { audioOut.join(300); } catch (InterruptedException ignored) {} }
            if (d != null) { try { d.stop(); } catch (Exception ignored) {} d.release(); }
            if (track != null) { try { track.stop(); } catch (Exception ignored) {} track.release(); track = null; }
        }

        private void release() {
            done = true;
            if (decodeThread != null) decodeThread.interrupt();
            stopVideo();
            stopAudio();
            try { socket.close(); } catch (Exception ignored) {}
        }
    }

    @Override protected void onResume() { super.onResume(); hideSystemUi(); }

    @Override
    protected void onDestroy() {
        closing = true;
        if (responder != null) responder.shutdown();
        try { if (server != null) server.close(); } catch (Exception ignored) {}
        Session s = current;
        if (s != null) s.close();
        super.onDestroy();
    }
}
