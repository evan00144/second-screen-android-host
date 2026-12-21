package io.github.evan00144.extendo;

import org.json.JSONException;
import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.Closeable;
import java.io.IOException;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;

/**
 * One pairing conversation with a host over its Wi-Fi port (blocking; run off the UI thread).
 *
 * <pre>
 * device: {"protocol":1,"pair":"start","device":...}   host: {"pair":"pin"}  (code on screen)
 * device: {"pair":"pake","x":X}                         host: {"pair":"pake","y":Y,"confirm":S}
 * device: {"pair":"confirm","confirm":C}                host: {"pair":"ok","token":...,"host":...,"id":fp}
 * </pre>
 */
final class WifiPairing implements Closeable {
    /** The code was wrong; the host keeps showing it for another try. */
    static final class WrongCodeException extends IOException {
        WrongCodeException(String message) {
            super(message);
        }
    }

    private static final int CONNECT_TIMEOUT_MS = 3_000;
    private static final int REPLY_TIMEOUT_MS = 10_000;

    private final WifiSocket socket;
    private final BufferedInputStream input;
    private final OutputStream output;
    private final String address;
    private final int port;

    private WifiPairing(WifiSocket socket, String address, int port) throws IOException {
        this.socket = socket;
        this.address = address;
        this.port = port;
        input = new BufferedInputStream(socket.tls.getInputStream(), 4096);
        output = socket.tls.getOutputStream();
        socket.tls.setSoTimeout(REPLY_TIMEOUT_MS);
    }

    /** Connects and asks the host to show a code. */
    static WifiPairing open(String address, int port, String device) throws IOException {
        if (!Spake2.selfTest()) {
            throw new IOException("Pairing self-test failed; this app build cannot pair");
        }
        WifiSocket socket;
        try {
            socket = WifiSocket.connect(address, port, null, CONNECT_TIMEOUT_MS);
        } catch (IOException e) {
            throw new IOException("Cannot reach " + address + ":" + port
                    + ". Is Extendo running with \"Allow Wi-Fi connections\" on?", e);
        }
        WifiPairing pairing = new WifiPairing(socket, address, port);
        try {
            JSONObject start = new JSONObject();
            start.put("protocol", 1);
            start.put("pair", "start");
            start.put("device", device);
            pairing.send(start);
            pairing.expect("pin");
            return pairing;
        } catch (JSONException e) {
            pairing.close();
            throw new IOException("Unable to build the pairing request", e);
        } catch (IOException | RuntimeException e) {
            pairing.close();
            throw e;
        }
    }

    /** Runs the PIN exchange; returns the paired host on success. */
    HostStore.Host submit(String pin, String fallbackName) throws IOException {
        try {
            Spake2.Start start = Spake2.start(pin, new SecureRandom());
            send(new JSONObject().put("pair", "pake").put("x", start.publicHex()));
            JSONObject reply = expect("pake");
            Spake2.Confirm confirm = Spake2.finish(pin, socket.fingerprint, start, reply.optString("y", null));
            byte[] serverConfirm = Spake2.unhex(reply.optString("confirm", ""));
            if (!MessageDigest.isEqual(serverConfirm, confirm.expectedServer)) {
                // A wrong code, or someone between us and the computer: never send our proof.
                throw new WrongCodeException("Wrong code. Check the code on the computer and try again.");
            }
            send(new JSONObject().put("pair", "confirm").put("confirm", Spake2.hex(confirm.client)));
            JSONObject ok = expect("ok");
            String token = ok.optString("token", "");
            String id = ok.optString("id", "");
            if (!token.matches("[0-9a-f]{64}") || !id.equals(Spake2.hex(socket.fingerprint))) {
                throw new ProtocolException("Host sent an invalid pairing result");
            }
            String name = ok.optString("host", "").trim();
            return new HostStore.Host(id, name.isEmpty() ? fallbackName : name, token, address, port);
        } catch (JSONException e) {
            throw new IOException("Unable to build the pairing message", e);
        }
    }

    private void send(JSONObject message) throws IOException {
        output.write((message.toString() + "\n").getBytes(StandardCharsets.UTF_8));
        output.flush();
    }

    private JSONObject expect(String step) throws IOException {
        String line = ConnectionManager.readLine(input);
        JSONObject reply;
        try {
            reply = new JSONObject(line);
        } catch (JSONException e) {
            throw new ProtocolException("Host sent an invalid pairing reply");
        }
        if (reply.has("error")) {
            String message = reply.optString("message", "pairing failed");
            if (message.toLowerCase(java.util.Locale.ROOT).contains("wrong pairing code")) {
                throw new WrongCodeException("Wrong code. Check the code on the computer and try again.");
            }
            throw new IOException(message);
        }
        if (!step.equals(reply.optString("pair"))) {
            throw new ProtocolException("Host sent an unexpected pairing reply");
        }
        return reply;
    }

    @Override
    public void close() {
        socket.close();
    }
}
