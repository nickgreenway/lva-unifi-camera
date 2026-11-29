// Person presence for the closest-camera tie-break.
//
// UniFi Protect reports smart detections on its realtime event stream. When a
// configured camera detects a person, the arbitration service is told that the
// camera "sees a person". The service counts a sighting for a few seconds, so
// while Protect says the detection is still in progress the sighting is
// repeated. Nothing is sent when the person leaves; the sighting simply lapses.
//
// This file has no Protect or socket dependencies so it can be tested alone.

const PERSON = "person";

// The configured camera a Protect event says has detected a person, or null.
export function personSighting(event, cameraIdsByProtectId) {
  if (event?.kind !== "smartDetect" || !Array.isArray(event.objectTypes)) {
    return null;
  }
  if (!event.objectTypes.includes(PERSON)) {
    return null;
  }

  return cameraIdsByProtectId.get(event.cameraId) ?? null;
}

export class PresenceTracker {
  // send(message): deliver one message to the arbitration service.
  // log(text): write one log line.
  constructor({ cameraIdsByProtectId, send, log }) {
    this.cameraIdsByProtectId = cameraIdsByProtectId;
    this.send = send;
    this.log = log;
    this.present = new Set();
  }

  // Call for every event from Protect's realtime stream.
  onEvent(event) {
    const cameraId = personSighting(event, this.cameraIdsByProtectId);
    if (cameraId === null) {
      return;
    }

    if (!this.present.has(cameraId)) {
      this.present.add(cameraId);
      this.log(`${cameraId} sees a person`);
    }
    this.report(cameraId);
  }

  // Call every few seconds. stillDetecting(protectId) says whether Protect
  // reports a smart detection in progress on that camera right now.
  refresh(stillDetecting) {
    for (const [protectId, cameraId] of this.cameraIdsByProtectId) {
      if (!this.present.has(cameraId)) {
        continue;
      }

      let detecting = false;
      try {
        detecting = stillDetecting(protectId) === true;
      } catch {
        detecting = false;
      }

      if (detecting) {
        this.report(cameraId);
      } else {
        this.present.delete(cameraId);
        this.log(`${cameraId} no longer sees a person`);
      }
    }
  }

  report(cameraId) {
    this.send({ type: "presence", camera: cameraId, person: true });
  }
}
