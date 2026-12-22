# Wireless domains

A domain connects QEMU radio endpoints through a shared medium. A profile tells nova-ve how the guest exposes a radio. It cannot install a driver, turn an ordinary Ethernet port into a radio inside the guest, or implement a new PCI device.

## Draw a wireless area

1. In the lower-left **+** menu choose **Wireless Area**. Drag a rectangle around the devices you want to connect. Press **Esc** to cancel.
2. Name the area and review the radios. When a stopped device's center falls inside one area, a single eligible radio can join automatically. For overlapping areas or multiple radios, choose a domain for each radio. Different radios on one device can use different domains.
3. Save the area. Drag its title to move it or a corner to resize it. Moving a device out releases automatic assignments only. Manual assignments stay in place. Stop a running device before changing its membership.
4. Select the area title to edit assignments or remove the rectangle while keeping the domain. Use **Wireless domains** for signal settings, credentials and domains without a rectangle.

Configure AP, station, bridge or mesh operation inside the guest if its driver and software support it. A template describes how to exchange frames. It does not assign an operating mode to the radio.

## Prepare the compute host

Provision a compatible external `vwifi-medium` on every host that will run wireless nodes. Check the default installation with:

```sh
/opt/nova-ve/bin/vwifi-medium --nova-version
sudo /opt/nova-ve/bin/nova-ve-net.py wifi-domain-capability
```

Expect `nova-v1` and `wifi-nova-v1`, respectively. The helper checks the medium and worker prerequisites, not guest compatibility. The installer does not distribute emulator binaries or their build inputs. Use only images, programs and protocol descriptions you have permission to use.

For a guest with an appropriate PCI driver, the only built-in profile is `builtin:vwifi-ath9k@1`. It requires x86-64, KVM access for the service account and an external QEMU 10.2.1 with the `vwifi-ath9k` device at `/opt/nova-ve/qemu/vwifi/bin/qemu-system-x86_64` by default. Leave the QEMU version override empty. Add the following to a QEMU template and configure the radio inside the guest:

```yaml
extras:
  wireless_endpoints:
    - id: radio0
      profile: builtin:vwifi-ath9k@1
```

For a guest that exchanges radio frames over Ethernet or virtio serial, supply a profile instead. No custom PCI build is needed for these attachments.

## Upload a template with its files

1. As an administrator, upload the disk separately in **Images & Templates**. For this example, use the QEMU image name `sample-radio`. The guest must understand the sample format below.
2. Choose **Templates → Upload template**. Upload a ZIP with the following two files at the indicated paths, without an enclosing project folder. A standalone `.yml` or `.yaml` file also works when there are no template attachments to install.
3. [Add nodes](adding-nodes.md) from the template. In the lab toolbar open **Wireless domains**, choose **New domain**, then **Fixed signal** or **Distance attenuation**. Select **Create domain** and **Add radio** for each endpoint. Use separate ordinary ports for wired links.
4. Start the nodes. Check the domain for transport errors and frame counts. Confirm association and traffic in the guests. A connected transport alone does not demonstrate association.

`sample-radio.yml`:

```yaml
type: qemu
name: Sample radio
image_aliases: [sample-radio]
cpu: 1
ram: 1024
ethernet: 2
console_type: telnet
extras:
  wireless_endpoints:
    - id: radio0
      profile: template:sample@1
      interface_index: 1
      frequency: 2437
```

`wireless_profiles/sample@1.json`:

```json
{
  "attachment": "ethernet",
  "transport": "ethernet",
  "receive": "fixed",
  "codec": {
    "kind": "ethernet", "format": "sample", "ethertype": 34997,
    "header_length": 14, "frequency": {"source": "endpoint"},
    "check_beacon": true
  },
  "inputs": [],
  "seed": {"renderer": "none"}
}
```

The second NIC (index 1) carries a 14-byte Ethernet header with EtherType `0x88b5`, followed by an 802.11 frame. The first NIC stays available for wired traffic. To select a frequency from a longer header, use a `frequency` object such as `{"source":"mhz","offset":14,"size":2,"endian":"little"}` with `header_length` of at least 16. `receive` controls how the medium receives frames for this endpoint: `fixed` uses a configured frequency in MHz, `guest` lets the guest drive tuning.

The upload API is `POST /api/library/templates/upload` with multipart field `file`. Use a new template key for a new version; uploads do not replace existing templates. Limit a ZIP to 64 files and 4 MiB both before and after decompression. YAML is limited to 256 KiB, individual profile and seed text files to 64 KiB, and each Wasm binary to 512 KiB. Include only referenced files. Use regular files with flat names under `wireless_profiles/`, not links or nested directories.

Use a standalone QEMU template in a ZIP. Select devices through the supported template fields. Raw `qemu_options` and management network settings are not accepted in a bundle. Keep `image:` resources with their matching disk, not in the template ZIP.

For direct installation, these are the default locations:

| Reference | Location |
| --- | --- |
| Template YAML | `/var/lib/nova-ve/templates/qemu/sample-radio.yml` |
| `template:sample@1` | `/var/lib/nova-ve/templates/qemu/sample-radio/wireless_profiles/sample@1.json` |
| `image:sample@1` | `/var/lib/nova-ve/images/qemu/sample-radio/wireless_profiles/sample@1.json` |

Store the processor and seed resources beside their profile. References never fall back to a different source. For multiple image versions, use a top-level `wireless_endpoint_versions` list. Each rule has `image_aliases` and `wireless_endpoints`; the first matching rule replaces the default endpoint list. Put more specific rules first.

There is no separate processor registry. New starts resolve the files and verify their content. Changing an installed file does not hot-swap an active processor. Stop and start the node to use changed files. Cluster starts verify the selected resources on the target host; a different profile digest is not interchangeable.

## Migrating older profiles

Remove `role` from every endpoint, including image-specific declarations. Replace the profile's `roles` object with the applicable top-level `inputs` and `seed`. If guest images need different startup files, give those configurations distinct profile names. Update processors that read the Connect event to accept only `mac` and `frequency`. Install matching files on each compute host before starting nodes.

## Guest configuration

With `renderer: none` configure the guest manually. For a guest that reads a `cidata` CD, set these two fields at the top level of the profile:

```json
{
  "inputs": ["ssid", "channel"],
  "seed": {"renderer": "files", "trigger": "ssid", "files": {"radio.json": "radio-settings.json"}}
}
```

Add `wireless_profiles/radio-settings.json` containing `{"name":"${ssid}","channel":"${channel}"}`. Values are substituted inside JSON strings. Supplying the SSID requests the seed. The guest must read the resulting `radio.json`. Plain `.cfg`, `.conf` and `.txt` outputs support restricted `key=value` lines, not scripts. For WPA2, declare `security` and `psk` inputs and use a JSON placeholder rather than storing a key in the template. The guest can read its generated media; the processor receives no seed or key through its configuration event.

## Stateful converters

Keep simple formats in JSON. For a protocol that needs a handshake, buffering or control channel, include a `.wasm` file, set `transport` to `wasm` and use one of these attachment and codec pairs:

```json
{"attachment":"ethernet","codec":{"kind":"wasm","abi":1,"module":"radio.wasm"}}
```

```json
{"attachment":"virtio-serial","codec":{"kind":"wasm","abi":1,"module":"radio.wasm","ports":["radio.control","radio.data"]}}
```

Ethernet requires `interface_index`. Remove it for serial. Give one or two serial ports unique guest-visible names. QEMU options, device IDs and socket paths are not processor parameters. The platform supplies the Wasmtime runtime from its backend dependencies.

### ABI 1

Export `memory`, `buffer() -> i32` and `event(kind: i32, port: i32, length: i32) -> i32`. Reserve 65,535 bytes from the `buffer()` offset. The host writes event bytes there. Return the number of output bytes at the same offset, or zero for no action. Each endpoint has its own instance; state lasts until disconnect. Use no imports, including WASI. The host limits memory, execution and output. A trap or invalid response fails the session, not the domain.

| Event | Input |
| --- | --- |
| 1 Connect | UTF-8 JSON with `mac` and `frequency` (MHz or null) |
| 2 Guest | One Ethernet packet without the transport prefix, or an arbitrary chunk of the selected serial byte stream |
| 3 Air | Radio record as defined below |
| 4 Timer | Empty |
| 5 Disconnect | Empty; no further delivery |

Output is a sequence of at most 32 records: one-byte operation, one-byte port, unsigned little-endian 16-bit payload length, then payload. Ports are zero-based; use port 0 except for guest data.

| Operation | Payload |
| --- | --- |
| 1 Write to guest | Ethernet packet or serial bytes |
| 2 Transmit | Radio record |
| 3 Readiness | One byte: 1 ready, 0 paused. Complete any handshake before declaring readiness. |
| 4 Timer | Little-endian unsigned 32-bit delay in milliseconds, 10–60,000. Replaces the previous one-shot timer. |

A radio record starts with three little-endian 16-bit values: unsigned frequency in MHz, signed RSSI in dBm and unsigned 802.11 frame length. The frame follows, then optional opaque bytes for peers using the same module. The host controls source identity and signal propagation. Allow for framing overhead within the medium's 8,192-byte body limit.

### Example processor

This example handles the sample Ethernet format on 2437 MHz. It signals readiness at connection, strips the Ethernet header on transmit and constructs a new broadcast header on receive. It is for testing a compatible guest, not a wireless driver. Save as `radio.wat` and compile to a raw Wasm binary. Upload only `wireless_profiles/radio.wasm` with the template and updated profile, not the WAT source.

```wat
(module
  (memory (export "memory") 1 1)
  (data $eth "\ff\ff\ff\ff\ff\ff\02\00\00\00\00\01\88\b5")
  (func (export "buffer") (result i32) i32.const 0)
  (func (export "event") (param $kind i32) (param i32) (param $len i32) (result i32)
    (local $n i32)
    (if (i32.eq (local.get $kind) (i32.const 1)) (then
      (i32.store (i32.const 0) (i32.const 0x00010003))
      (i32.store8 (i32.const 4) (i32.const 1))
      (return (i32.const 5))))
    (if (i32.eq (local.get $kind) (i32.const 2)) (then
      (if (i32.lt_u (local.get $len) (i32.const 24)) (then (return (i32.const 0))))
      (if (i32.ne (i32.load16_u (i32.const 12)) (i32.const 0xb588)) (then (return (i32.const 0))))
      (local.set $n (i32.sub (local.get $len) (i32.const 14)))
      (if (i32.gt_u (local.get $n) (i32.const 8192)) (then (return (i32.const 0))))
      (memory.copy (i32.const 10) (i32.const 14) (local.get $n))
      (i32.store16 (i32.const 0) (i32.const 2))
      (i32.store16 (i32.const 2) (i32.add (local.get $n) (i32.const 6)))
      (i32.store (i32.const 4) (i32.const 2437))
      (i32.store16 (i32.const 8) (local.get $n))
      (return (i32.add (local.get $n) (i32.const 10)))))
    (if (i32.eq (local.get $kind) (i32.const 3)) (then
      (local.set $n (i32.load16_u (i32.const 4)))
      (memory.copy (i32.const 18) (i32.const 6) (local.get $n))
      (memory.init $eth (i32.const 4) (i32.const 0) (i32.const 14))
      (i32.store16 (i32.const 0) (i32.const 1))
      (i32.store16 (i32.const 2) (i32.add (local.get $n) (i32.const 14)))
      (return (i32.add (local.get $n) (i32.const 18)))))
    i32.const 0))
```
