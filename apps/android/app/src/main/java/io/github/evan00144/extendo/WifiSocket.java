package io.github.evan00144.extendo;

import java.io.Closeable;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;

import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509TrustManager;

/**
 * A TLS connection to the host's Wi-Fi port, trusted by certificate fingerprint.
 *
 * <p>With an expected fingerprint (a paired host) any other certificate is refused. Without
 * one (pairing) the certificate is accepted and its fingerprint recorded; pairing binds that
 * fingerprint into the PIN exchange, so a man in the middle fails the confirmation.
 */
final class WifiSocket implements Closeable {
    private static final int TLS_HANDSHAKE_TIMEOUT_MS = 4_000;
    // DSCP CS5: Wi-Fi access points map it to the WMM video queue (matches the host).
    private static final int TRAFFIC_CLASS_VIDEO = 0xA0;

    final Socket raw;
    final SSLSocket tls;
    final byte[] fingerprint;

    private WifiSocket(Socket raw, SSLSocket tls, byte[] fingerprint) {
        this.raw = raw;
        this.tls = tls;
        this.fingerprint = fingerprint;
    }

    static WifiSocket connect(String address, int port, byte[] expectedFingerprint, int connectTimeoutMs)
            throws IOException {
        Socket raw = new Socket();
        try {
            raw.setTcpNoDelay(true);
            raw.setKeepAlive(true);
            try {
                raw.setTrafficClass(TRAFFIC_CLASS_VIDEO);
            } catch (IOException ignored) {
                // Best effort; some networks/kernels refuse it.
            }
            raw.connect(new InetSocketAddress(address, port), connectTimeoutMs);
            raw.setSoTimeout(TLS_HANDSHAKE_TIMEOUT_MS);
            PinnedTrust trust = new PinnedTrust(expectedFingerprint);
            SSLContext context = SSLContext.getInstance("TLS");
            context.init(null, new TrustManager[] {trust}, null);
            SSLSocket tls = (SSLSocket) context.getSocketFactory().createSocket(raw, address, port, true);
            tls.setUseClientMode(true);
            tls.startHandshake();
            byte[] seen = trust.seen;
            if (seen == null) {
                throw new IOException("Host did not present a certificate");
            }
            return new WifiSocket(raw, tls, seen);
        } catch (GeneralSecurityException e) {
            closeQuietly(raw);
            throw new IOException("TLS unavailable: " + e.getMessage(), e);
        } catch (IOException | RuntimeException e) {
            closeQuietly(raw);
            throw e;
        }
    }

    /** Closing the TCP socket first unblocks a reader stuck inside the TLS layer. */
    @Override
    public void close() {
        closeQuietly(raw);
        closeQuietly(tls);
    }

    private static void closeQuietly(Closeable closeable) {
        try {
            closeable.close();
        } catch (IOException | RuntimeException ignored) {
            // Best effort teardown.
        }
    }

    private static final class PinnedTrust implements X509TrustManager {
        private final byte[] expected;
        volatile byte[] seen;

        PinnedTrust(byte[] expected) {
            this.expected = expected;
        }

        @Override
        public void checkServerTrusted(X509Certificate[] chain, String authType)
                throws CertificateException {
            if (chain == null || chain.length == 0) {
                throw new CertificateException("no certificate");
            }
            byte[] fingerprint = Spake2.sha256(chain[0].getEncoded());
            if (expected != null && !MessageDigest.isEqual(fingerprint, expected)) {
                throw new CertificateException("the computer's identity changed; pair again");
            }
            seen = fingerprint;
        }

        @Override
        public void checkClientTrusted(X509Certificate[] chain, String authType)
                throws CertificateException {
            throw new CertificateException("client certificates are not used");
        }

        @Override
        public X509Certificate[] getAcceptedIssuers() {
            return new X509Certificate[0];
        }
    }
}
