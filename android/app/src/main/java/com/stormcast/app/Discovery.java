package com.stormcast.app;

import android.content.Context;
import android.net.wifi.WifiManager;

import org.json.JSONObject;

import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.InterfaceAddress;
import java.net.NetworkInterface;
import java.net.SocketTimeoutException;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/** Finds receivers on the Wi-Fi, and answers searches when this device is a receiver. */
public final class Discovery {

    public static final class Device {
        public final String name, host, kind;
        public final int port;
        Device(String name, String host, int port, String kind) {
            this.name = name; this.host = host; this.port = port; this.kind = kind;
        }
        @Override public String toString() {
            String icon = "tv".equals(kind) ? "📺" : "pc".equals(kind) ? "💻" : "📱";
            return icon + "  " + name + "   (" + host + ")";
        }
    }

    private Discovery() {}

    /** Broadcasts a search and collects answers for timeoutMs. Blocking: call off the UI thread. */
    public static List<Device> search(Context ctx, int timeoutMs) {
        Map<String, Device> found = new LinkedHashMap<>();
        WifiManager wm = (WifiManager) ctx.getApplicationContext().getSystemService(Context.WIFI_SERVICE);
        WifiManager.MulticastLock lock = wm.createMulticastLock("stormcast-search");
        lock.acquire();
        try (DatagramSocket s = new DatagramSocket()) {
            s.setBroadcast(true);
            s.setSoTimeout(250);
            byte[] q = Protocol.DISCOVER.getBytes(StandardCharsets.US_ASCII);
            List<InetAddress> targets = broadcastAddresses();
            List<InetAddress> sweep = subnetHosts();
            int sweeps = 0;
            long end = System.currentTimeMillis() + timeoutMs;
            long nextSend = 0;
            byte[] buf = new byte[2048];
            while (System.currentTimeMillis() < end) {
                if (System.currentTimeMillis() >= nextSend) {
                    List<InetAddress> now = new ArrayList<>(targets);
                    if (sweeps++ < 2) now.addAll(sweep);   // routers often drop broadcasts: ask each address too
                    for (InetAddress a : now) {
                        try { s.send(new DatagramPacket(q, q.length, a, Protocol.DISCOVERY_PORT)); } catch (Exception ignored) {}
                    }
                    nextSend = System.currentTimeMillis() + 500;
                }
                DatagramPacket p = new DatagramPacket(buf, buf.length);
                try {
                    s.receive(p);
                } catch (SocketTimeoutException e) {
                    continue;
                }
                try {
                    JSONObject o = new JSONObject(new String(p.getData(), 0, p.getLength(), StandardCharsets.UTF_8));
                    String host = p.getAddress().getHostAddress();
                    if (isLocal(host)) continue;
                    found.put(host, new Device(o.optString("name", host), host,
                            o.optInt("port", Protocol.STREAM_PORT), o.optString("kind", "tv")));
                } catch (Exception ignored) {}
            }
        } catch (Exception ignored) {
        } finally {
            lock.release();
        }
        return new ArrayList<>(found.values());
    }

    static List<InetAddress> broadcastAddresses() {
        List<InetAddress> out = new ArrayList<>();
        try {
            out.add(InetAddress.getByName("255.255.255.255"));
            for (NetworkInterface ni : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!ni.isUp() || ni.isLoopback()) continue;
                for (InterfaceAddress ia : ni.getInterfaceAddresses()) {
                    if (ia.getBroadcast() != null) out.add(ia.getBroadcast());
                }
            }
        } catch (Exception ignored) {}
        return out;
    }

    static List<InetAddress> subnetHosts() {
        List<InetAddress> out = new ArrayList<>();
        try {
            for (NetworkInterface ni : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!ni.isUp() || ni.isLoopback()) continue;
                for (InterfaceAddress ia : ni.getInterfaceAddresses()) {
                    if (!(ia.getAddress() instanceof Inet4Address) || ia.getNetworkPrefixLength() < 22) continue;
                    byte[] b = ia.getAddress().getAddress();
                    for (int i = 1; i < 255; i++) {
                        b[3] = (byte) i;
                        out.add(InetAddress.getByAddress(b.clone()));
                    }
                }
            }
        } catch (Exception ignored) {}
        return out;
    }

    static boolean isLocal(String host) {
        try {
            for (NetworkInterface ni : Collections.list(NetworkInterface.getNetworkInterfaces()))
                for (InetAddress a : Collections.list(ni.getInetAddresses()))
                    if (a.getHostAddress().equals(host)) return true;
        } catch (Exception ignored) {}
        return false;
    }

    public static String localIp() {
        try {
            for (NetworkInterface ni : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!ni.isUp() || ni.isLoopback()) continue;
                for (InetAddress a : Collections.list(ni.getInetAddresses()))
                    if (a instanceof Inet4Address && !a.isLoopbackAddress()) return a.getHostAddress();
            }
        } catch (Exception ignored) {}
        return "?";
    }

    /** Answers searches while running (receiver side). */
    public static final class Responder extends Thread {
        private final String reply;
        private final WifiManager.MulticastLock lock;
        private volatile DatagramSocket socket;

        public Responder(Context ctx, String name, String kind, int maxW, int maxH, boolean hevc, int fps4k, int fps1440) {
            super("stormcast-responder");
            setDaemon(true);
            reply = "{\"name\":\"" + Protocol.esc(name) + "\",\"port\":" + Protocol.STREAM_PORT + ",\"kind\":\"" + kind
                    + "\",\"maxW\":" + maxW + ",\"maxH\":" + maxH + ",\"hevc\":" + hevc
                    + ",\"fps4k\":" + fps4k + ",\"fps1440\":" + fps1440 + "}";
            WifiManager wm = (WifiManager) ctx.getApplicationContext().getSystemService(Context.WIFI_SERVICE);
            lock = wm.createMulticastLock("stormcast-receiver");
        }

        @Override public void run() {
            lock.acquire();
            byte[] r = reply.getBytes(StandardCharsets.UTF_8);
            try (DatagramSocket s = new DatagramSocket(null)) {
                socket = s;
                s.setReuseAddress(true);
                s.setBroadcast(true);
                s.bind(new java.net.InetSocketAddress(Protocol.DISCOVERY_PORT));
                byte[] buf = new byte[256];
                while (!isInterrupted()) {
                    DatagramPacket p = new DatagramPacket(buf, buf.length);
                    s.receive(p);
                    String q = new String(p.getData(), 0, p.getLength(), StandardCharsets.US_ASCII).trim();
                    if (Protocol.DISCOVER.equals(q))
                        s.send(new DatagramPacket(r, r.length, p.getAddress(), p.getPort()));
                }
            } catch (Exception ignored) {
            } finally {
                if (lock.isHeld()) lock.release();
            }
        }

        public void shutdown() {
            interrupt();
            DatagramSocket s = socket;
            if (s != null) s.close();
        }
    }
}
