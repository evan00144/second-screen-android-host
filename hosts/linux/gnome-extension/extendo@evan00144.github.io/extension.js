// Extendo Quick Settings toggle for the extendo-host daemon (io.github.evan00144.Extendo).
// The daemon does the work; this only shows its state and flips its switches.

import GObject from 'gi://GObject';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import {QuickMenuToggle, SystemIndicator} from 'resource:///org/gnome/shell/ui/quickSettings.js';

const PRODUCT_NAME = 'Extendo';
const BUS_NAME = 'io.github.evan00144.Extendo';
const OBJECT_PATH = '/io/github/evan00144/Extendo';

const HostProxy = Gio.DBusProxy.makeProxyWrapper(`
<node>
  <interface name="${BUS_NAME}">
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

// [subtitle, status line] for the host's State property.
function describe(proxy) {
    if (!proxy?.g_name_owner)
        return ['Not running', 'Click to start the Extendo service'];
    const device = proxy.Device || 'the device';
    switch (proxy.State) {
    case 'streaming':
        return ['Display connected', `Extending to ${device}`];
    case 'connected':
        return proxy.Detail?.startsWith('starting')
            ? ['Connecting…', `Creating the display for ${device}`]
            : ['Device connected', 'Open the Extendo app on the device'];
    case 'unauthorized':
        return ['Allow USB debugging', 'Accept the USB debugging prompt on the device'];
    case 'waiting':
        return ['Waiting for device', proxy.Detail || 'No device connected. Plug in an Android device over USB.'];
    case 'error':
        return ['Error', proxy.Detail || 'See: journalctl --user -u extendo'];
    default:
        return ['Off', 'Display disconnected'];
    }
}

const ExtendoToggle = GObject.registerClass({
    Signals: {'state-changed': {}},
}, class ExtendoToggle extends QuickMenuToggle {
    constructor(icon) {
        super({title: PRODUCT_NAME, gicon: icon, toggleMode: false});
        this._icon = icon;
        this._proxy = null;
        this._signals = [];

        this.menu.setHeader(icon, PRODUCT_NAME);
        this._connectItem = this.menu.addAction('Connect display', () => this._toggle());
        this._autoLaunch = new PopupMenu.PopupSwitchMenuItem('Open the app when plugged in', true);
        this._autoLaunch.connect('toggled', (_item, state) => this._call('SetAutoLaunch', state));
        this.menu.addMenuItem(this._autoLaunch);
        this.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._status = new PopupMenu.PopupMenuItem('', {reactive: false});
        this.menu.addMenuItem(this._status);

        this.connect('clicked', () => this._toggle());

        new HostProxy(Gio.DBus.session, BUS_NAME, OBJECT_PATH, (proxy, error) => {
            if (error) {
                console.error(`extendo: ${error.message}`);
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

    get _enabled() {
        return this._proxy?.g_name_owner ? Boolean(this._proxy.Enabled) : false;
    }

    _toggle() {
        // Calling auto-starts the daemon through D-Bus activation when it is not running.
        this._call('SetEnabled', !this._enabled);
    }

    _call(method, value) {
        if (!this._proxy)
            return;
        this._proxy[`${method}Remote`](value, (_result, error) => {
            if (error)
                console.error(`extendo: ${method} failed: ${error.message}`);
        });
    }

    _sync() {
        const [subtitle, status] = describe(this._proxy);
        const running = Boolean(this._proxy?.g_name_owner);
        this.checked = this._enabled;
        this.subtitle = subtitle;
        this.menu.setHeader(this._icon, PRODUCT_NAME, subtitle);
        this._connectItem.label.text = this._enabled ? 'Disconnect display' : 'Connect display';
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

const ExtendoIndicator = GObject.registerClass({
    Signals: {'sessions-changed': {}},
}, class ExtendoIndicator extends SystemIndicator {
    constructor(icon) {
        super();
        this._indicator = this._addIndicator();
        this._indicator.gicon = icon;
        this._toggle = new ExtendoToggle(icon);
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

export default class ExtendoExtension extends Extension {
    enable() {
        const icon = Gio.FileIcon.new(this.dir.resolve_relative_path('icons/extendo-symbolic.svg'));
        this._indicator = new ExtendoIndicator(icon);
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
