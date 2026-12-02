import { createECDH, randomBytes } from 'node:crypto';

const key = createECDH('prime256v1');
key.generateKeys();
const publicKey = key.getPublicKey().toString('base64url');
const privateKey = Buffer.concat([Buffer.alloc(32), key.getPrivateKey()]).subarray(-32).toString('base64url');
const token = randomBytes(32).toString('base64url');
process.stdout.write(`PUSH_VAPID_PUBLIC_KEY=${publicKey}\nPUSH_VAPID_PRIVATE_KEY=${privateKey}\nPUSH_GATEWAY_TOKEN=${token}\n`);
