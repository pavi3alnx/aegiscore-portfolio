import { randomInt } from "node:crypto";
import { writeFile } from "node:fs/promises";
import { demoCredentialsPath, demoUsers } from "../src/lib/demo-users.js";

const rotate = process.argv.includes("--rotate");
const alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789";
const generatePassword = () =>
  Array.from({ length: 12 }, () => alphabet[randomInt(alphabet.length)]).join(
    "",
  );
const passwords = new Set<string>();
const lines = demoUsers.map(({ email, role }) => {
  let password = generatePassword();
  while (passwords.has(password)) password = generatePassword();
  passwords.add(password);
  return `${role}\t${email}\t${password}`;
});

try {
  await writeFile(demoCredentialsPath, `${lines.join("\n")}\n`, {
    encoding: "utf8",
    mode: 0o600,
    flag: rotate ? "w" : "wx",
  });
  console.log(
    `Generated role, email and unique password entries for ${demoUsers.length} demo users in the ignored local credential file.`,
  );
} catch {
  console.error(
    rotate
      ? "Credential file could not be written."
      : "Credential file already exists or could not be written. Use --rotate only when intentionally replacing all demo passwords.",
  );
  process.exitCode = 1;
}
