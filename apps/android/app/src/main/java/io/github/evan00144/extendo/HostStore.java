package io.github.evan00144.extendo;

import android.content.Context;
import android.content.SharedPreferences;

/**
 * The computer this tablet is paired with for Wi-Fi: its certificate fingerprint (the
 * identity), the token it issued, and where it was last reached. One host at a time;
 * pairing with another computer replaces it. Backups are disabled for the app, so the
 * token stays on the device.
 */
final class HostStore {
    static final class Host {
        final String fingerprint;
        final String name;
        final String token;
        final String address;
        final int port;

        Host(String fingerprint, String name, String token, String address, int port) {
            this.fingerprint = fingerprint;
            this.name = name;
            this.token = token;
            this.address = address;
            this.port = port;
        }

        /** The `id` TXT value the host announces over mDNS. */
        String announcedId() {
            return fingerprint.length() >= 16 ? fingerprint.substring(0, 16) : fingerprint;
        }
    }

    private static final String PREFERENCES = "extendo-wifi-host";
    private final SharedPreferences preferences;

    HostStore(Context context) {
        preferences = context.getApplicationContext()
                .getSharedPreferences(PREFERENCES, Context.MODE_PRIVATE);
    }

    synchronized Host load() {
        String fingerprint = preferences.getString("fingerprint", null);
        String token = preferences.getString("token", null);
        if (fingerprint == null || token == null) {
            return null;
        }
        return new Host(fingerprint,
                preferences.getString("name", "computer"),
                token,
                preferences.getString("address", null),
                preferences.getInt("port", ConnectionManager.LAN_PORT));
    }

    synchronized void save(Host host) {
        preferences.edit()
                .putString("fingerprint", host.fingerprint)
                .putString("name", host.name)
                .putString("token", host.token)
                .putString("address", host.address)
                .putInt("port", host.port)
                .apply();
    }

    synchronized void rememberAddress(String fingerprint, String address, int port) {
        if (!fingerprint.equals(preferences.getString("fingerprint", null))
                || (address.equals(preferences.getString("address", null))
                && port == preferences.getInt("port", 0))) {
            return;
        }
        preferences.edit().putString("address", address).putInt("port", port).apply();
    }

    /** The host forgot this device (or the user unpaired it). */
    synchronized void forget(String fingerprint) {
        if (fingerprint == null || fingerprint.equals(preferences.getString("fingerprint", null))) {
            preferences.edit().clear().apply();
        }
    }
}
