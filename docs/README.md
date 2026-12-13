# Documentation

## Using Auren

- [Install and troubleshoot](install.md): requirements, setup, optional integrations, and removal.
- [Auren on macOS](macos.md): the Mac preview: install, permissions, and what differs from Omarchy.
- [Talking to Auren](daemon.md): keys, interruptions, voice settings, and logs.
- [Safety](safety.md): approval levels, bound confirmations, the send judge, and limitations.
- [Privacy](privacy.md): what leaves the laptop and what stays on disk.
- [Phone remote](phone.md): the Android app: pairing, Wi-Fi and Tailscale, the inbox, sharing, and the protocol.
- [Mascots](mascot.md): controls, preferences, animation, and adding characters.
- [Bar plugin](bar-plugin.md): pages, keyboard navigation, and settings.
- [Updates and releases](releases.md): release-only updates and the maintainer publishing procedure.
- [Roadmap](roadmap.md): current capabilities and planned work.

## Developing Auren

- [Contributing](../CONTRIBUTING.md): development install, checks, and pull requests.
- [Architecture](architecture.md): component ownership, integration rules, and install layout.
- [IPC contract](ipc.md): sockets, commands, state fields, and files.
- [Hands](hands.md): tool implementations and notes from testing them.
- [System profile](system-profile.md): detected context and redaction.
- [Changelog](../CHANGELOG.md): release notes.

## Plans and design notes

- [Phone app plan](phone-plan.md): Android remote design decisions, transport, safety, and scope.
- [Arch package plan](plans/arch-package.md): packaging layout, per-user setup, and update flow.

The [voice](decisions/0001-assistant-voice.md), [speech recognition](decisions/0002-speech-to-text.md),
and [brain](decisions/0003-brain.md) decisions explain the selected providers and runtime tradeoffs.
