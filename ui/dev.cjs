// Bypass npm's .cmd wrappers for both concurrently and Next.js. They can
// split Windows checkout paths containing "&" (https://github.com/npm/cli/issues/4225).
const { concurrently } = require("concurrently");
const { scripts } = require("./package.json");

const { result } = concurrently(
  [
    { name: "ui", command: scripts["dev:next"] },
    { name: "api", command: scripts["dev:server"] },
  ],
  {
    cwd: __dirname,
    prefix: "name",
    killOthersOn: ["failure", "success"],
    killSignal: "SIGINT",
    successCondition: "first",
  }
);

result.catch(() => {
  process.exitCode = 1;
});
