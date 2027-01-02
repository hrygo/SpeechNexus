import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import {
  ContractValidationError,
  validateRequest,
  validateResponse,
} from "../src/acoustic_voice-http.ts";

const fixtures = JSON.parse(
  readFileSync(
    new URL("../../../tests/fixtures/contracts/acoustic-voice-http.json", import.meta.url),
    "utf8",
  ),
);

for (const example of fixtures.examples) {
  test(`acoustic-voice-http: ${example.id}`, () => {
    const value = structuredClone(example.value);
    if (example.kind === "request") {
      if (example.valid) {
        assert.equal(validateRequest(example.operation, value), value);
      } else {
        assert.throws(
          () => validateRequest(example.operation, value),
          (err) => err instanceof ContractValidationError,
        );
      }
    } else if (example.valid) {
      assert.equal(validateResponse(example.operation, example.status, value), value);
    } else {
      assert.throws(
        () => validateResponse(example.operation, example.status, value),
        (err) => err instanceof ContractValidationError,
      );
    }
  });
}
