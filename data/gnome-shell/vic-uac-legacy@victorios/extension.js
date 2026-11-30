// Turns off GNOME Shell's built-in polkit agent so the User Account Control agent can take over.
const Main = imports.ui.main;

class VicUacExtension {
    enable() {
        Main.componentManager._disableComponent('polkitAgent');
    }

    disable() {
        Main.componentManager._enableComponent('polkitAgent');
    }
}

function init() {
    return new VicUacExtension();
}
