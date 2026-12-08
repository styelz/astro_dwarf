 ++Work In Progress Release++

If you find any bugs or have any suggestions for the application, please create an issue here:
[https://github.com/styelz/astro_dwarf/issues/new/choose](https://github.com/styelz/astro_dwarf/issues/new/choose)

- The first time you open Aladin on the SKY page, the map appears straight away. Previously that first visit could sit on “Loading Aladin Lite…” for about half a minute, and only the next open was quick.
- The packaged Mac app now asks for Local Network and Bluetooth permission, so it can reach the telescope over Wi-Fi and set up its network. Previously a packaged build could be blocked from both while the same app launched from Terminal still worked.
- When the telescope is already on the home Wi-Fi you entered, setup leaves that connection in place. Previously it asked the telescope to join the network again.
