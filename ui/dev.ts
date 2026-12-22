// Bypass npm's .cmd wrappers for both concurrently and Next.js. They can
// split Windows checkout paths containing "&" (https://github.com/npm/cli/issues/4225).
import { concurrently } from "concurrently";
import manifest from "./package.json" with { type: "json" };

const { scripts } = manifest;
const { result } = concurrently(
  [
    { name: "ui", command: scripts["dev:next"] },
    { name: "api", command: scripts["dev:server"] },
  ],
  {
    cwd: import.meta.dirname,
    prefix: "name",
    killOthersOn: ["failure", "success"],
    killSignal: "SIGINT",
    successCondition: "first",
  },
);

result.catch(() => {
  process.exitCode = 1;
});
