# Problems and errors

[← README](../README.md)

Problems are not only logged, they are reported in Home Assistant:

- **Cloud connection sensor:** whether the integration is connected, since
  when, the last error and how many times it reconnected.
- **Repairs:** a repair appears in two cases:
  - the Aiphone cloud stays unreachable for 5 minutes;
  - the cloud refuses the ring topic, so rings would be missed.

  Each one explains what to do and disappears once the problem is gone.
- **Problem entity and `aiphone_jo_error` event:** fired on every problem,
  with `type`, `message`, `at`, `entry_id` and `device_id`. The types are
  `connection_lost`, `cloud_unreachable`, `auth_refused`,
  `ring_topic_refused`, `ring_snapshot_failed`, `camera_failed`,
  `call_failed` and `command_failed`.
- **Diagnostics:** they keep the recent connections, problems and the
  signaling of the last call.

The Problem entity shows the **last** problem, even once it is solved. After a
lost connection, it still says so while the Cloud connection sensor is back to
connected. Use the sensor and the repairs for the current state.

Messages never contain the identifiers of the terminal. Example of a
notification for lasting problems only:

```yaml
automation:
  - alias: Intercom problem
    triggers:
      - trigger: event
        event_type: aiphone_jo_error
    conditions:
      - condition: template
        value_template: >
          {{ trigger.event.data.type not in ["connection_lost", "camera_failed"] }}
    actions:
      - action: notify.mobile_app_my_phone
        data:
          title: "Intercom problem"
          message: "{{ trigger.event.data.message }}"
```

## No video received

A camera image or live view starts a monitoring session, pushes it into
go2rtc, then waits 20 seconds for video.

When nothing at all reached go2rtc 6 seconds after it answered (no track,
no byte), the session is closed and a new one started, twice at most: when
the video comes, its first packets arrive 1 to 4 seconds after the answer,
and a session that received nothing by then never does. This happens with
some installations about once in six sessions, at random, while the Aiphone
cloud reports the session as fine; the new session usually works. Each one
is logged as a warning (`Camera session received nothing, starting another
one`) and kept in the diagnostics with the outcome `no_media`.

On the third session, go2rtc opens the encryption (DTLS) itself instead of
waiting for the Aiphone relay to open it, which the relay's offer allows:
go2rtc is told that the relay only accepts it (`setup:passive`), the relay
that go2rtc opens it (`setup:active`). Such a session is marked
`encryption: go2rtc` in the diagnostics, its report ends with `encryption
opened by go2rtc`, and when it works a warning says so (`Camera session
worked with the encryption opened by go2rtc`): they tell whether the relay
does better this way.

When the video still does not come, the `camera_failed` problem says how far
the session got, for example:

```text
No video received (no pushed session; seen from 0.5 s to 18.1 s with no track, 0 bytes received, path udp host ipv4 public by 0.5 s; answered 21.1 s ago; offer: audio sendonly PCMU, video sendonly H264, setup actpass, 2 udp host ipv4 public; answer: audio recvonly PCMU, video recvonly H264, setup active, 4 udp host ipv4 private)
```

The first part is what go2rtc holds when the wait ends:

- **`pushed session: no track`:** go2rtc still has the session but no media
  reached it.
- **`video 0 packets`:** the video track was set up but stayed empty.
- **`no pushed session`:** go2rtc has no session any more. It drops a
  session as soon as its connection ends (closed by the Aiphone relay, lost,
  or failed encryption).

The second part is what the session did during the wait, in seconds after
go2rtc answered the offer:

- **`seen from … to …`:** when go2rtc listed the session, and what it had
  received when last seen. Without `to`, it is still there.
- **`path udp host ipv4 public by …`:** go2rtc found a network path to the
  Aiphone relay: its transport (`udp`, `tcp`), the kind of candidate of the
  relay (`host`, `srflx`, `prflx`, `relay`) and the class of its address
  (`ipv4` or `ipv6`; `public`, `private`, `link-local` or `loopback`).
- **`no path found`:** go2rtc never reached the relay: firewall, UDP
  blocked, no usable candidate. go2rtc keeps such a session 30 seconds, so
  it is still listed when the wait ends.
- **`never seen`:** go2rtc never listed the session.
- **`go2rtc slow to answer (up to … s)`:** reading the state of the stream
  took more than a second: go2rtc, or the machine, is struggling.
- **`Home Assistant busy (woke up … s late)`:** the wait loop woke up late:
  Home Assistant's event loop was busy (another integration, a slow
  machine).

The last part is what was negotiated: how long ago go2rtc answered
(`no offer pushed`: the session never reached go2rtc), then what the relay's
offer and go2rtc's answer held: each media with its direction and codecs,
the encryption role (`setup`), and the candidates counted by transport, kind
and class of address.

No address nor identifier is reported: only fixed words, codec names, counts
and durations.

## Camera diagnostics

Problems are reported once per kind of error until an image succeeds. The
diagnostics keep everything, so that one diagnostics file explains a
problem. The journal is stored privately and survives a restart of Home
Assistant: records from before the last restart are marked `before_restart`.

**`camera_sessions`:** the last 60 session starts. For each: the station,
what it was for (`image`, `live_view`, `command`), the `attempt` (2 and 3
for the sessions started again after ones that received nothing), the
`encryption` (`go2rtc` when go2rtc opened it, on the third), the outcome
(`video`, `no_media`, `no_video`, `negotiated`, `interrupted`, `failed: …`)
and its steps, in seconds after the start:

| Field | Step |
| --- | --- |
| `idle_s` | Seconds since the previous session ended |
| `cloud_connected`, `cloud_rx_age_s` | The cloud connection at the start, and how long ago it last sent a message |
| `request_s` | The stream is ready, the station is asked for a session |
| `offer_s` | The relay's offer is received |
| `answer_s` | go2rtc answered it |
| `negotiated_s` | The station accepted the answer |
| `seen_s`, `last_seen_s` | go2rtc listed the session (from, and until when if it dropped it) |
| `path`, `path_s` | Network path found to the relay, and by when |
| `media_s` | First media (any track or byte) reached go2rtc, in seconds after its answer |
| `video_s` | First video packets (or `failed_s`: when the start failed) |
| `image_s` | The image was made from the video |
| `polls`, `slowest_poll_s` | Readings of the stream state while waiting, and the slowest one |
| `loop_lag_s` | How late Home Assistant's event loop woke up the wait, at worst |
| `timeline` | Each change of go2rtc's state of the session while video was awaited |
| `signals` | The Aiphone cloud's signalling for the session: message ids, results, who ended it |
| `negotiations` | Sessions negotiated: more than one when the station renewed it |
| `end`, `ended_s` | Why and when it was closed |
| `events` | What happened meanwhile: viewers, renewals, failed images |

`end` is `released` (image taken), `unused` (no viewer left), `no_media`
(started again), `no_video`,
`live_ended` (the station ended it, or its renewal gave up),
`another_station`, `call_started`, `ring_image` or `unload`.

**`camera`:**

- `state`: what the session does now, its users and viewers, the stations
  resting after a refusal, whether the relay stream is used.
- `images`: for each station, what its camera answered to the image
  requests: `fresh` (a new image), `cached` (the last one), `none`, and
  `gave_up` (Home Assistant stopped waiting after 10 seconds: it shows no
  image). Also the age of the cached image, whether it was taken before the
  last restart, when the last one was taken and the last error.
- `viewers`: the last 40 live views opened by a browser: whether each
  `started` a session or `joined` one, when it was handed to go2rtc
  (`ready_s`) and answered (`answered_s`), how it ended (`left`,
  `left_early`, `stopped: …`, `error: …`) and what go2rtc had sent the
  viewers of the stream: `sent` is read every 5 seconds while the browser
  watches (`sent_s`: when last read), `sent_at_close` when the live view
  closes, often after go2rtc already dropped the browser (`no viewer`).
  `nothing sent` or `video 0 packets` means the browser was connected but
  received no video.
- `image_requests`: the last 80 image requests, with the station, the
  answer and how long it took.
- `go2rtc`: its version, whether Home Assistant runs it, and the state of
  the streams of this integration.
- `log`: the last 80 warnings and errors of this integration and of Home
  Assistant's go2rtc (which logs those of the go2rtc process), with
  addresses, e-mails, URLs and long identifiers masked.

Every failed session is also logged as a warning with its whole record
("Camera session failed"), even when the problem is not reported again.
With debug logging, each session, live view and signalling message is logged
too.

## Monitoring sessions left open

The intercom refuses every new monitoring session ("busy") while one is left
open on the station, for example a session given up because the station did
not answer in time, or lost with the connection. The integration:

- keeps a history of its monitoring sessions with their status;
- closes again, once each, the sessions that may still be open: after each
  connection to the cloud (so also after a restart), and when the station
  answers busy;
- stores only the sessions that went wrong and how they ended, privately,
  so that they can still be closed after a restart. Nothing is written for
  ordinary sessions. At most 50 are kept, for 15 days at most;
- shows the recent history in the diagnostics (`sessions`), with the time
  of each session but not its identifier.

## Reporting a problem

Open an [issue](https://github.com/gclem/hass-aiphone-jo/issues) and attach:

- the integration version, shown in **Settings → Devices & services → Aiphone
  JO**;
- the diagnostics: device page → ⋮ → **Download diagnostics**. They are
  redacted, but check them before sharing;
- the error messages from **Settings → System → Logs**.

See [CONTRIBUTING.md](../CONTRIBUTING.md) for the details.
