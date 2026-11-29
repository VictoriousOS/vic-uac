// Turns off GNOME Shell's built-in polkit agent so the Winnux UAC agent can take over.
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

export default class WinnuxUacExtension extends Extension {
    enable() {
        Main.componentManager._disableComponent('polkitAgent');
    }

    disable() {
        Main.componentManager._enableComponent('polkitAgent');
    }
}
