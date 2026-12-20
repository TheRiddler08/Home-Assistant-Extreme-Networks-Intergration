# Lock OPNsense so only you can change it

These steps make sure that nothing but you, from your own computer, can log in to OPNsense, run
commands over SSH or change it from the web page. Home Assistant and the gatekeeper need no access
to OPNsense: the gatekeeper's `opnsense-apply` asks you for a temporary key when you run it.

Menu names are from recent OPNsense releases and can differ slightly in yours. Do the steps in
order, from your own computer, and keep a console open (the Proxmox console of the OPNsense VM)
in case a rule locks you out.

Replace `10.10.10.41` with your computer's address. Give that computer a fixed address (a DHCP
reservation) first, so the rules keep matching it.

## 1. Your own admin user with an SSH key

1. On your computer, make a key if you have none: `ssh-keygen -t ed25519`.
2. **System → Access → Users**: edit your own admin user (or add one in the `admins` group).
   - Paste your public key (`~/.ssh/id_ed25519.pub`) into **Authorized keys**.
   - Set **Login shell** to `/bin/sh` or `/bin/csh` for this user only.
3. For every other user: set **Login shell** to `/sbin/nologin`, and remove any you don't use.
4. Give `root` a long, unique password that you keep offline. You won't log in as root over SSH.

## 2. SSH: keys only, your user only, LAN only

**System → Settings → Administration → Secure Shell**:

- **Enable Secure Shell**: on (or off, if you only ever use the console).
- **Root login**: off ("Permit root user login" unticked).
- **Authentication method**: password login off ("Permit password login" unticked), so only keys work.
- **Listen interfaces**: LAN only (never WAN).
- **Login group**: `admins`.

Test from your computer before you close the console: `ssh youruser@10.10.10.1`, then `sudo -s`
or `su` for root commands.

## 3. The web page: HTTPS, LAN only, short sessions

**System → Settings → Administration → Web GUI**:

- **Protocol**: HTTPS, with **HTTP Strict Transport Security** on.
- **Listen interfaces**: LAN only.
- **Session timeout**: 30 minutes or less.
- **Login messages / autocomplete**: leave login autocomplete off.

## 4. Two-step login for the web page

1. **System → Access → Servers → Add**: type **Local + Timebased One Time Password**, name it `Local TOTP`.
2. **System → Access → Users**: edit your user, tick **Generate new secret (160 bit)**, save, then
   click **Click to unhide** and scan the QR code with an authenticator app.
3. **System → Access → Tester**: pick `Local TOTP` and test your user. The password is your
   authenticator code followed by your password (unless you ticked "Reverse token order").
4. Only once the test passes: **System → Settings → Administration → Authentication → Server**:
   pick `Local TOTP`.

## 5. Firewall: only your computer reaches OPNsense's SSH and web page

**Firewall → Rules → LAN**, add two rules at the **top**:

1. **Pass**, protocol TCP, source `10.10.10.41`, destination **This Firewall**, destination ports
   22 (SSH) and 443 (HTTPS). Description: "Admin from my PC".
   - Only if you use the onboarding portal (step 6b): one more **Pass**, protocol TCP, source
     Home Assistant's address, destination **This Firewall**, port 443 only (no SSH).
     Description: "Home Assistant reads the router".
2. **Block**, protocol TCP, source **LAN net**, destination **This Firewall**, destination ports
   22 and 443 (and 80 if the web page also listens there). Description: "No admin from the rest of LAN".

Do the same on every other internal interface (VLANs), with only the block rule. Keep the existing
rules that let devices use OPNsense for DNS (53) and DHCP. Apply, then check that your computer
still reaches the web page and SSH, and that another device can't.

When those rules work, you can turn off the anti-lockout rule: **System → Settings →
Administration → Disable web GUI redirect rule / Anti-lockout**: ticked. Your "Admin from my PC"
rule now does its job.

## 6. No standing API keys that can change anything

1. **System → Access → Users**: on every user, open **API keys** and delete them all.
2. In Home Assistant, remove any OPNsense entry that uses an admin key (Settings → Devices &
   services), so it keeps no key that can change the router.
3. When you run `aerohive-gatekeeper opnsense-apply`, make a key on your own user just before,
   paste it when asked (it isn't saved), and delete the key right after.

## 6b. A read-only key for the onboarding portal (only if you use it)

On OPNsense, the onboarding portal needs Home Assistant to read the router's ARP table (which
device has which address): that's how it knows which device is asking and shows the approved
password to that device only. Give Home Assistant its own user that can read, and nothing else.

1. **System → Access → Users → Add**: user name `homeassistant-read`, a long random password,
   **Login shell** `/sbin/nologin`, and not in any group (above all not `admins`).
2. Save, then edit the user again. Under **Privileges**, add only:
   - **Lobby: Dashboard** (hostname and version; Home Assistant needs this one to connect)
   - **Diagnostics: ARP Table** (which device has which address: the portal needs this)
   - optional: **Status: Interfaces** (ports and traffic shown in Home Assistant)

   Don't add DHCP, Dnsmasq, Gateways, Firewall or System pages: those privileges also allow
   changing what they show.
3. Under **API keys**, press **+** to make a key for this user; the browser downloads it.
4. In Home Assistant: **Add integration → Aerohive → OPNsense router (API key)**, with the router's address
   and that key and secret. Then delete the downloaded key file.
5. Add the firewall rule from step 5 that lets Home Assistant's address reach port 443.

Home Assistant can then read the router but not change it: anything it tries to change (a
network setup apply, a restart) is refused by OPNsense. Network changes still go through
`opnsense-apply` with a temporary admin key, as in step 6.

Privilege names are from recent OPNsense releases and can differ slightly in yours; **System →
Access → Users**, then the user's **Effective Privileges**, shows what it has.

## 7. The console and Proxmox

- **System → Settings → Administration → Console**: tick **Password protect the console menu**.
- The Proxmox web page (port 8006) opens the OPNsense console, so lock it too: turn on two-step login
  for your Proxmox user (Datacenter → Permissions → Two Factor), and allow port 8006 only from your
  computer (Datacenter → Firewall, or a rule on OPNsense if Proxmox sits behind it).

## 8. Keep it updated and watch it

- **System → Firmware → Updates**: check and update regularly.
- **System → Log Files → Audit** (or **General**) shows logins; look for ones you don't recognise.

## What this doesn't cover

- Anyone with your computer, your SSH key or your authenticator can still get in: keep them safe.
- Physical access to the Proxmox host or its console bypasses all of this.
