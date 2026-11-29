// Turns off GNOME Shell's built-in polkit agent so the Winnux UAC agent can take over.
const Main = imports.ui.main;

class WinnuxUacExtension {
    enable() {
        Main.componentManager._disableComponent('polkitAgent');
    }

    disable() {
        Main.componentManager._enableComponent('polkitAgent');
    }
}

function init() {
    return new WinnuxUacExtension();
}
