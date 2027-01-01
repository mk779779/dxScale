import { Socket } from 'node:net';

function unexpectedNetwork() {
  console.error('The offline example attempted to access the network.');
  throw new Error('Network access is disabled in the example test.');
}

Socket.prototype.connect = unexpectedNetwork;
globalThis.fetch = unexpectedNetwork;
