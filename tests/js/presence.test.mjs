import assert from "node:assert/strict";
import { test } from "node:test";

import {
  PresenceTracker,
  personSighting,
} from "../../unifi-camera-voice/rootfs/opt/unifi-camera-voice/presence.mjs";

const cameras = new Map([
  ["protect-id-1", "camera_1"],
  ["protect-id-2", "camera_2"],
]);

function smartDetect(cameraId, ...objectTypes) {
  return { kind: "smartDetect", cameraId, eventId: "event", at: 0, objectTypes };
}

function tracker() {
  const sent = [];
  const logged = [];
  const instance = new PresenceTracker({
    cameraIdsByProtectId: cameras,
    send: (message) => sent.push(message),
    log: (line) => logged.push(line),
  });
  return { instance, sent, logged };
}

test("a person detection on a configured camera is a sighting", () => {
  assert.equal(personSighting(smartDetect("protect-id-2", "person"), cameras), "camera_2");
  assert.equal(
    personSighting(smartDetect("protect-id-1", "vehicle", "person"), cameras),
    "camera_1",
  );
});

test("other detections, other cameras and other events are not", () => {
  assert.equal(personSighting(smartDetect("protect-id-1", "vehicle"), cameras), null);
  assert.equal(personSighting(smartDetect("protect-id-1"), cameras), null);
  assert.equal(personSighting(smartDetect("someone-elses-camera", "person"), cameras), null);
  assert.equal(
    personSighting({ kind: "motionDetected", cameraId: "protect-id-1" }, cameras),
    null,
  );
  assert.equal(personSighting({ kind: "smartDetect", cameraId: "protect-id-1" }, cameras), null);
  assert.equal(personSighting(null, cameras), null);
});

test("a sighting is reported and logged once per appearance", () => {
  const { instance, sent, logged } = tracker();

  instance.onEvent(smartDetect("protect-id-2", "person"));
  instance.onEvent(smartDetect("protect-id-2", "person"));

  assert.deepEqual(sent, [
    { type: "presence", camera: "camera_2", person: true },
    { type: "presence", camera: "camera_2", person: true },
  ]);
  assert.deepEqual(logged, ["camera_2 sees a person"]);
});

test("a detection still in progress keeps being reported", () => {
  const { instance, sent, logged } = tracker();
  instance.onEvent(smartDetect("protect-id-1", "person"));

  instance.refresh((protectId) => protectId === "protect-id-1");
  instance.refresh((protectId) => protectId === "protect-id-1");

  assert.equal(sent.length, 3);
  assert.deepEqual(logged, ["camera_1 sees a person"]);
});

test("when the detection ends the reports stop and the next one is logged again", () => {
  const { instance, sent, logged } = tracker();
  instance.onEvent(smartDetect("protect-id-1", "person"));

  instance.refresh(() => false);
  instance.refresh(() => true);

  assert.equal(sent.length, 1, "nothing is sent after the person has gone");
  assert.deepEqual(logged, ["camera_1 sees a person", "camera_1 no longer sees a person"]);

  instance.onEvent(smartDetect("protect-id-1", "person"));
  assert.equal(logged.at(-1), "camera_1 sees a person");
});

test("cameras are tracked independently", () => {
  const { instance, sent } = tracker();
  instance.onEvent(smartDetect("protect-id-1", "person"));
  instance.onEvent(smartDetect("protect-id-2", "person"));
  sent.length = 0;

  instance.refresh((protectId) => protectId === "protect-id-2");

  assert.deepEqual(sent, [{ type: "presence", camera: "camera_2", person: true }]);
});

test("a failing state lookup counts as no longer detecting", () => {
  const { instance, sent, logged } = tracker();
  instance.onEvent(smartDetect("protect-id-1", "person"));

  instance.refresh(() => {
    throw new Error("camera vanished");
  });

  assert.equal(sent.length, 1);
  assert.equal(logged.at(-1), "camera_1 no longer sees a person");
});
