package io.github.evan00144.extendo;

import java.math.BigInteger;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.SecureRandom;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

/**
 * Client half of the Wi-Fi pairing exchange: SPAKE2 over the RFC 3526 2048-bit MODP
 * group, bound to the host's TLS certificate fingerprint.
 *
 * <p>Must stay byte-for-byte identical to hosts/linux/extendo/pairing.py; both sides are
 * pinned to the vector in hosts/linux/tests/test_wifi.py (see {@link #selfTest()}).
 */
final class Spake2 {
    static final BigInteger P = new BigInteger(
            "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD129024E088A67CC74020BBEA63B139B22514A0879"
                    + "8E3404DDEF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245E485B576625E7EC6F44C42E9A637ED6B"
                    + "0BFF5CB6F406B7EDEE386BFB5A899FA5AE9F24117C4B1FE649286651ECE45B3DC2007CB8A163BF0598DA4836"
                    + "1C55D39A69163FA8FD24CF5F83655D23DCA3AD961C62F356208552BB9ED529077096966D670C354E4ABC9804"
                    + "F1746C08CA18217C32905E462E36CE3BE39E772C180E86039B2783A2EC07A28FB5C55DF06F4C52C9DE2BCBF6"
                    + "955817183995497CEA956AE515D2261898FA051015728E5A8AACAA68FFFFFFFFFFFFFFFF", 16);
    static final BigInteger Q = P.subtract(BigInteger.ONE).shiftRight(1);
    static final BigInteger G = BigInteger.valueOf(2);
    static final int ELEMENT_BYTES = 256;
    static final BigInteger M = elementFromLabel("extendo-spake2-M");
    static final BigInteger N = elementFromLabel("extendo-spake2-N");

    /** The device's secret and public share for one pairing attempt. */
    static final class Start {
        final BigInteger x;
        final BigInteger bigX;

        Start(BigInteger x, BigInteger bigX) {
            this.x = x;
            this.bigX = bigX;
        }

        String publicHex() {
            return hex(encode(bigX));
        }
    }

    /** What the host must prove, and what the device answers once it has. */
    static final class Confirm {
        final byte[] expectedServer;
        final byte[] client;

        Confirm(byte[] expectedServer, byte[] client) {
            this.expectedServer = expectedServer;
            this.client = client;
        }
    }

    private Spake2() {
    }

    static Start start(String pin, SecureRandom random) {
        BigInteger x;
        do {
            x = new BigInteger(Q.bitLength(), random);
        } while (x.signum() <= 0 || x.compareTo(Q) >= 0);
        return start(pin, x);
    }

    static Start start(String pin, BigInteger x) {
        BigInteger bigX = G.modPow(x, P).multiply(M.modPow(pinScalar(pin), P)).mod(P);
        return new Start(x, bigX);
    }

    /** @throws ProtocolException if the host's share is not a valid group element. */
    static Confirm finish(String pin, byte[] fingerprint, Start start, String hostShareHex)
            throws ProtocolException {
        BigInteger bigY = decodeElement(hostShareHex);
        BigInteger w = pinScalar(pin);
        BigInteger k = bigY.multiply(N.modPow(Q.subtract(w), P)).mod(P).modPow(start.x, P);
        byte[] key = sha256(
                "extendo-pair-v1".getBytes(StandardCharsets.US_ASCII),
                fingerprint,
                encode(start.bigX),
                encode(bigY),
                encode(k),
                fixed(w, 32));
        return new Confirm(hmac(key, "server-confirm"), hmac(key, "client-confirm"));
    }

    static BigInteger decodeElement(String text) throws ProtocolException {
        if (text == null || text.length() != ELEMENT_BYTES * 2) {
            throw new ProtocolException("Host sent a malformed pairing value");
        }
        BigInteger value;
        try {
            value = new BigInteger(text, 16);
        } catch (NumberFormatException e) {
            throw new ProtocolException("Host sent a malformed pairing value");
        }
        if (value.compareTo(BigInteger.ONE) <= 0
                || value.compareTo(P.subtract(BigInteger.ONE)) >= 0
                || !value.modPow(Q, P).equals(BigInteger.ONE)) {
            throw new ProtocolException("Host sent an invalid pairing value");
        }
        return value;
    }

    static BigInteger pinScalar(String pin) {
        byte[] digest = sha256("extendo-pin-v1:".getBytes(StandardCharsets.US_ASCII),
                pin.getBytes(StandardCharsets.UTF_8));
        return new BigInteger(1, digest).mod(Q);
    }

    static byte[] encode(BigInteger value) {
        return fixed(value, ELEMENT_BYTES);
    }

    private static BigInteger elementFromLabel(String label) {
        byte[] seed = label.getBytes(StandardCharsets.US_ASCII);
        byte[] wide = new byte[ELEMENT_BYTES];
        for (int counter = 0; counter < ELEMENT_BYTES / 32; counter++) {
            byte[] block = sha256(seed, new byte[] {(byte) counter});
            System.arraycopy(block, 0, wide, counter * 32, 32);
        }
        return new BigInteger(1, wide).mod(P).modPow(BigInteger.valueOf(2), P);
    }

    private static byte[] fixed(BigInteger value, int length) {
        byte[] raw = value.toByteArray();
        if (raw.length == length) {
            return raw;
        }
        byte[] out = new byte[length];
        if (raw.length > length) {
            // Only a leading sign byte can make it longer.
            System.arraycopy(raw, raw.length - length, out, 0, length);
        } else {
            System.arraycopy(raw, 0, out, length - raw.length, raw.length);
        }
        return out;
    }

    static byte[] sha256(byte[]... parts) {
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            for (byte[] part : parts) {
                digest.update(part);
            }
            return digest.digest();
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException("SHA-256 unavailable", e);
        }
    }

    private static byte[] hmac(byte[] key, String message) {
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(key, "HmacSHA256"));
            return mac.doFinal(message.getBytes(StandardCharsets.US_ASCII));
        } catch (GeneralSecurityException e) {
            throw new IllegalStateException("HMAC-SHA256 unavailable", e);
        }
    }

    static String hex(byte[] bytes) {
        char[] digits = "0123456789abcdef".toCharArray();
        char[] out = new char[bytes.length * 2];
        for (int i = 0; i < bytes.length; i++) {
            out[i * 2] = digits[(bytes[i] >> 4) & 0xF];
            out[i * 2 + 1] = digits[bytes[i] & 0xF];
        }
        return new String(out);
    }

    static byte[] unhex(String text) throws ProtocolException {
        if (text == null || text.length() % 2 != 0) {
            throw new ProtocolException("malformed hex value");
        }
        byte[] out = new byte[text.length() / 2];
        for (int i = 0; i < out.length; i++) {
            int high = Character.digit(text.charAt(i * 2), 16);
            int low = Character.digit(text.charAt(i * 2 + 1), 16);
            if (high < 0 || low < 0) {
                throw new ProtocolException("malformed hex value");
            }
            out[i] = (byte) ((high << 4) | low);
        }
        return out;
    }

    /**
     * The shared vector from hosts/linux/tests/test_wifi.py; a mismatch means the app could
     * never pair with the host, so it is checked before the first pairing attempt.
     */
    static boolean selfTest() {
        try {
            byte[] fingerprint = new byte[32];
            for (int i = 0; i < 32; i++) {
                fingerprint[i] = (byte) i;
            }
            String pin = "482915";
            Start start = start(pin, new BigInteger("1234567890ABCDEF", 16));
            BigInteger y = new BigInteger("FEDCBA0987654321", 16);
            BigInteger bigY = G.modPow(y, P).multiply(N.modPow(pinScalar(pin), P)).mod(P);
            Confirm confirm = finish(pin, fingerprint, start, hex(encode(bigY)));
            return hex(sha256(encode(M))).startsWith("2168e98349fa5c75")
                    && hex(sha256(encode(N))).startsWith("297522ffb0c19462")
                    && start.publicHex().startsWith("e64510bb507deda7")
                    && hex(encode(bigY)).startsWith("b448885fd5e64764")
                    && hex(confirm.expectedServer).equals(
                    "7e886db0985fa93f15e1b0738cae6d88ae2802aa01c3de718bb2dea60a4e6179")
                    && hex(confirm.client).equals(
                    "081ba26bb22d61432e04b439a698318f862cbf6e0c865d9494fc99028bdc6c8e");
        } catch (ProtocolException e) {
            return false;
        }
    }
}
