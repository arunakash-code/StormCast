package com.stormcast.app;

import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;

/**
 * StormCast wire protocol (the "TVC1" magic is kept for compatibility) (shared with the Windows app).
 *
 * TCP to port 47801:  "TVC1" | int32 jsonLength | json (UTF-8)
 * then packets:       uint8 type | uint8 flags | int64 ptsMicros | int32 length | payload
 *   type 1 VIDEO_CONFIG  payload = int32 width | int32 height | codec config (Annex-B SPS/PPS[/VPS])
 *   type 2 VIDEO_FRAME   payload = Annex-B access unit, flags bit0 = key frame
 *   type 3 AUDIO_CONFIG  payload = int32 sampleRate | int32 channels | AAC AudioSpecificConfig
 *   type 4 AUDIO_FRAME   payload = raw AAC frame
 * Discovery: UDP "TVCAST?" to port 47800, receivers answer with a JSON line.
 * All integers are big-endian.
 */
public final class Protocol {
    public static final int DISCOVERY_PORT = 47800;
    public static final int STREAM_PORT = 47801;
    public static final byte[] MAGIC = "TVC1".getBytes(StandardCharsets.US_ASCII);
    public static final String DISCOVER = "TVCAST?";

    public static final int VIDEO_CONFIG = 1, VIDEO_FRAME = 2, AUDIO_CONFIG = 3, AUDIO_FRAME = 4;

    private Protocol() {}

    public static void writeHeader(DataOutputStream out, String json) throws IOException {
        byte[] b = json.getBytes(StandardCharsets.UTF_8);
        out.write(MAGIC);
        out.writeInt(b.length);
        out.write(b);
        out.flush();
    }

    public static String readHeader(DataInputStream in) throws IOException {
        byte[] m = new byte[4];
        in.readFully(m);
        for (int i = 0; i < 4; i++) if (m[i] != MAGIC[i]) throw new IOException("Not a StormCast stream");
        int n = in.readInt();
        if (n < 0 || n > 65536) throw new IOException("Bad header");
        byte[] b = new byte[n];
        in.readFully(b);
        return new String(b, StandardCharsets.UTF_8);
    }

    /** One packet; the caller synchronizes on the stream. */
    public static void writePacket(DataOutputStream out, int type, int flags, long pts, byte[] a, int aOff, int aLen,
                                   byte[] prefix) throws IOException {
        int pre = prefix == null ? 0 : prefix.length;
        out.writeByte(type);
        out.writeByte(flags);
        out.writeLong(pts);
        out.writeInt(pre + aLen);
        if (pre > 0) out.write(prefix);
        out.write(a, aOff, aLen);
    }

    public static byte[] ints(int a, int b) {
        return new byte[]{(byte) (a >>> 24), (byte) (a >>> 16), (byte) (a >>> 8), (byte) a,
                (byte) (b >>> 24), (byte) (b >>> 16), (byte) (b >>> 8), (byte) b};
    }

    public static String esc(String s) {
        return s.replace("\\", "\\\\").replace("\"", "\\\"");
    }
}
