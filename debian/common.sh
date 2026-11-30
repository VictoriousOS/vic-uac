# Shared by the maintainer scripts.
# Other polkit agents that would grab the session before ours. dpkg-divert --rename
# moves them aside (also future copies installed by upgrades) and puts them back on removal.
VIC_AGENT_AUTOSTART="
/etc/xdg/autostart/polkit-kde-authentication-agent-1.desktop
/etc/xdg/autostart/polkit-gnome-authentication-agent-1.desktop
/etc/xdg/autostart/polkit-mate-authentication-agent-1.desktop
/etc/xdg/autostart/lxqt-policykit-agent.desktop
/etc/xdg/autostart/lxpolkit.desktop
"
VIC_AGENT_UNITS="plasma-polkit-agent.service"
VIC_CINNAMON_AGENT=/usr/share/cinnamon/js/ui/polkitAuthenticationAgent.js
