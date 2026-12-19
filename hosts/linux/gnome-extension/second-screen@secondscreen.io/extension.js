// Quick Settings toggle for the second-screen host daemon (io.secondscreen.Host).
// The daemon does the work; this only shows its state and flips its switches.

import GObject from 'gi://GObject';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {QuickMenuToggle, SystemIndicator} from 'resource:///org/gnome/shell/ui/quickSettings.js';

const BUS_NAME = 'io.secondscreen.Host';
const OBJECT_PATH = '/io/secondscreen/Host';
const ICON = 'video-display-symbolic';

const HostProxy = Gio.DBusProxy.makeProxyWrapper(`
<node>
  <interface name="io.secondscreen.Host">
    <method name="SetEnabled"><arg name="enabled" type="b" direction="in"/></method>
    <method name="SetAutoLaunch"><arg name="enabled" type="b" direction="in"/></method>
    <property name="Enabled" type="b" access="read"/>
    <property name="AutoLaunch" type="b" access="read"/>
    <property name="State" type="s" access="read"/>
    <property name="Device" type="s" access="read"/>
    <property name="Detail" type="s" access="read"/>
    <property name="Sessions" type="u" access="read"/>
  </interface>
</node>`);

function describe(proxy) {
    if (!proxy?.g_name_owner)
        return ['Layanan tidak berjalan', 'Klik untuk menyalakan'];
    const device = proxy.Device || 'Tablet';
    switch (proxy.State) {
    case 'streaming':
        return [device, `Layar kedua aktif di ${device}`];
    case 'connected':
        return proxy.Detail?.startsWith('starting')
            ? ['Menyiapkan layar…', `Membuat monitor untuk ${device}`]
            : ['Tablet terhubung', 'Buka aplikasi Second Screen di tablet'];
    case 'unauthorized':
        return ['Izinkan USB debugging', 'Terima dialog izin di tablet'];
    case 'waiting':
        return ['Menunggu tablet', proxy.Detail || 'Colok tablet lewat USB'];
    case 'error':
        return ['Error', proxy.Detail || 'Lihat: journalctl --user -u second-screen'];
    default:
        return ['Mati', 'Monitor virtual tidak dibuat'];
    }
}

const SecondScreenToggle = GObject.registerClass({
    Signals: {'state-changed': {}},
}, class SecondScreenToggle extends QuickMenuToggle {
    constructor() {
        super({title: 'Second Screen', iconName: ICON, toggleMode: false});
        this._proxy = null;
        this._signals = [];

        this.menu.setHeader(ICON, 'Second Screen');
        this._autoLaunch = new PopupMenu.PopupSwitchMenuItem('Buka app otomatis saat dicolok', true);
        this._autoLaunch.connect('toggled', (_item, state) => this._call('SetAutoLaunch', state));
        this.menu.addMenuItem(this._autoLaunch);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._status = new PopupMenu.PopupMenuItem('', {reactive: false});
        this.menu.addMenuItem(this._status);

        this.connect('clicked', () => {
            const enabled = this._proxy?.g_name_owner ? Boolean(this._proxy.Enabled) : false;
            // Calling auto-starts the daemon through D-Bus activation when it is not running.
            this._call('SetEnabled', !enabled);
        });

        new HostProxy(Gio.DBus.session, BUS_NAME, OBJECT_PATH, (proxy, error) => {
            if (error) {
                console.error(`second-screen: ${error.message}`);
                return;
            }
            if (this._destroyed)
                return;
            this._proxy = proxy;
            this._signals.push(proxy.connect('g-properties-changed', () => this._sync()));
            this._signals.push(proxy.connect('notify::g-name-owner', () => this._sync()));
            this._sync();
        }, null, Gio.DBusProxyFlags.DO_NOT_AUTO_START_AT_CONSTRUCTION);
        this._sync();
    }

    get ownSessions() {
        return this._proxy?.g_name_owner ? this._proxy.Sessions ?? 0 : 0;
    }

    get busy() {
        return Boolean(this._proxy?.g_name_owner) &&
            ['connected', 'streaming'].includes(this._proxy.State);
    }

    get streaming() {
        return Boolean(this._proxy?.g_name_owner) && this._proxy.State === 'streaming';
    }

    _call(method, value) {
        if (!this._proxy)
            return;
        this._proxy[`${method}Remote`](value, (_result, error) => {
            if (error)
                console.error(`second-screen: ${method} failed: ${error.message}`);
        });
    }

    _sync() {
        const [subtitle, status] = describe(this._proxy);
        const running = Boolean(this._proxy?.g_name_owner);
        this.checked = running && Boolean(this._proxy.Enabled);
        this.subtitle = subtitle;
        this.menu.setHeader(ICON, 'Second Screen', subtitle);
        this._status.label.text = status;
        this._autoLaunch.setToggleState(running ? Boolean(this._proxy.AutoLaunch) : true);
        this._autoLaunch.setSensitive(running);
        this.emit('state-changed');
    }

    destroy() {
        this._destroyed = true;
        for (const id of this._signals)
            this._proxy.disconnect(id);
        this._signals = [];
        this._proxy = null;
        super.destroy();
    }
});

const SecondScreenIndicator = GObject.registerClass({
    Signals: {'sessions-changed': {}},
}, class SecondScreenIndicator extends SystemIndicator {
    constructor() {
        super();
        this._indicator = this._addIndicator();
        this._indicator.iconName = ICON;
        this._toggle = new SecondScreenToggle();
        this._toggle.connect('state-changed', () => {
            this._sync();
            this.emit('sessions-changed');
        });
        this.quickSettingsItems.push(this._toggle);
        this._sync();
    }

    get ownSessions() {
        return this._toggle.ownSessions;
    }

    get busy() {
        return this._toggle.busy;
    }

    _sync() {
        this._indicator.visible = this._toggle.streaming;
    }

    destroy() {
        this.quickSettingsItems.forEach(item => item.destroy());
        super.destroy();
    }
});

// GNOME's orange "screen sharing" pill counts every ScreenCast session, including
// the two this host needs for the virtual monitor, and clicking it stops them all
// (the tablet then reconnects at once). Hide it only while every session is ours;
// any other screen share still shows it, at most SHOW_DELAY_MS later (the
// session count arrives over D-Bus slightly after GNOME sees a new session).
const SHOW_DELAY_MS = 1000;

class SharingIndicatorFilter {
    constructor(indicator) {
        this._indicator = indicator;
        this._sharing = Main.panel.statusArea.screenSharing;
        if (!this._sharing?._handles || typeof this._sharing._sync !== 'function') {
            this._sharing = null;
            return;
        }
        const filter = this;
        const original = this._sharing._sync;
        this._original = original;
        this._sharing._sync = function () {
            filter._filteredSync(this, original);
        };
        this._signal = indicator.connect('sessions-changed', () => this._sharing._sync());
        this._sharing._sync();
    }

    _filteredSync(sharing, original) {
        const handles = sharing._handles.size;
        const ours = this._indicator.ownSessions;
        if (this._showId) {
            GLib.source_remove(this._showId);
            this._showId = 0;
        }
        if (handles > 0 && handles <= ours) {
            if (sharing._hideIndicatorId) {
                GLib.source_remove(sharing._hideIndicatorId);
                delete sharing._hideIndicatorId;
            }
            sharing.hide();
            return;
        }
        if (handles > ours && !sharing.visible && (ours > 0 || this._indicator.busy)) {
            this._showId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, SHOW_DELAY_MS, () => {
                this._showId = 0;
                if (sharing._handles.size > this._indicator.ownSessions)
                    original.call(sharing);
                return GLib.SOURCE_REMOVE;
            });
            return;
        }
        original.call(sharing);
    }

    destroy() {
        if (!this._sharing)
            return;
        if (this._showId)
            GLib.source_remove(this._showId);
        this._indicator.disconnect(this._signal);
        delete this._sharing._sync;  // back to the prototype method
        this._sharing._sync();
        this._sharing = null;
    }
}

export default class SecondScreenExtension extends Extension {
    enable() {
        this._indicator = new SecondScreenIndicator();
        Main.panel.statusArea.quickSettings.addExternalIndicator(this._indicator);
        this._filter = new SharingIndicatorFilter(this._indicator);
    }

    disable() {
        this._filter?.destroy();
        this._filter = null;
        this._indicator?.destroy();
        this._indicator = null;
    }
}
