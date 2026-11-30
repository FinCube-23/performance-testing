// On-chain sync test for the Kong publisher path (FinCube after the event-driven overhaul).
//
// Why this script exists: onchain-sync.js documents the archived run, which sent one request to the DAO service and
// one to the user-management service (UMS) per transaction. Since the overhaul (FinCube f9dce514) the path is
// different: the audit-trail row is created only when Kong's rabbitmq-publisher plugin publishes a request that
// carries onChainData, the DAO route is the single entry point, and the UMS verification is created by a consumer,
// not by a POST (that route no longer exists). So this script sends ONE request per iteration, to the DAO proposal
// route, not two as in the archived run: request counts and latencies are not like-for-like with the archived run.
//
// The payload mirrors what the FinCube frontend sends when a member proposal is created
// (frontend/app/features/proposal-create/components/member-proposal.tsx:151-167). The UMS consumer drops the event
// silently unless context.organizationId exists and signedBy equals that organization admin's wallet, so run
// scripts/setup_fixtures.sh first (run_experiment.sh checks it).
//
//   BEARER_TOKEN=... k6 run -e BASE_URL=http://localhost:3000 -e VUS=1 -e ITERATIONS=5 test-methods/onchain-sync-kong.js
//
// Settings (-e): BASE_URL (default http://localhost:3000), ITERATIONS (default 1800), VUS (default 30),
// ORG_ID (default 1), SIGNED_BY (default 0x8152f498E91df80bE19a28C83d8596F59FbA80bD), CHAIN_ID (default "11155111").
// The token is read from the environment (BEARER_TOKEN) only; never pass it with -e on the command line.
// Each iteration uses the next dataset hash, in dataset order, once: a repeated hash is rejected by the DAO and UMS
// and makes the audit-trail consumer redeliver forever, so reset the transaction tables between runs.
import http from "k6/http";
import { check, sleep } from "k6";
import { SharedArray } from "k6/data";
import exec from "k6/execution";
import { etherscanTransactionData } from "../datasets/etherscan-transaction-data.js";

const BASE_URL = __ENV.BASE_URL || "http://localhost:3000";
const URL_DAO = `${BASE_URL}/dao-service/proposal-service`;
const ORG_ID = Number.parseInt(__ENV.ORG_ID || "1", 10);
const SIGNED_BY = __ENV.SIGNED_BY || "0x8152f498E91df80bE19a28C83d8596F59FbA80bD";
const CHAIN_ID = String(__ENV.CHAIN_ID || "11155111");
const BEARER_TOKEN = __ENV.BEARER_TOKEN || "";
const DAO_SUCCESS_STATUS = 201; // NestJS POST default; the DAO controller sets no other code

const transactions = new SharedArray("transactions", function () {
  return etherscanTransactionData;
});

export const options = {
  vus: Number(__ENV.VUS || 30),
  iterations: Number(__ENV.ITERATIONS || 1800), // one per transaction hash
  duration: "15m", // upper bound for the whole test
  thresholds: {
    http_req_duration: ["p(95)<5000"],
    http_req_failed: ["rate<0.1"],
  },
};

export function setup() {
  if (!BEARER_TOKEN) {
    exec.test.abort("BEARER_TOKEN is not set in the environment");
  }
  if (!Number.isInteger(ORG_ID)) {
    exec.test.abort("ORG_ID must be an integer");
  }
  if (options.iterations > transactions.length) {
    exec.test.abort(
      `ITERATIONS (${options.iterations}) exceeds the ${transactions.length} hashes in the dataset; each hash is used once`
    );
  }
  console.log(
    `Starting: ${options.iterations} iterations, ${options.vus} VUs, 1 request per iteration (DAO proposal route), organization ${ORG_ID}, chain ${CHAIN_ID}`
  );
}

export default function () {
  const index = exec.scenario.iterationInTest; // unique across all VUs: the dataset hash for this iteration
  const transactionHash = transactions[index].trx_hash;

  const payload = {
    proposal_type: "membership",
    onChainData: {
      transactionHash,
      signedBy: SIGNED_BY,
      signedWith: "metamask",
      chainId: CHAIN_ID,
      context: {
        __typename: "ProposalAdded",
        description: `Membership proposal for transaction ${index + 1}`,
        organizationId: ORG_ID,
        proposalType: "membership",
      },
    },
  };

  const res = http.post(URL_DAO, JSON.stringify(payload), {
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${BEARER_TOKEN}`,
    },
    tags: { endpoint: "dao-service", transactionHash },
  });

  const ok = check(
    res,
    { [`DAO proposal - status is ${DAO_SUCCESS_STATUS}`]: (r) => r.status === DAO_SUCCESS_STATUS },
    { transactionHash }
  );
  if (!ok) {
    console.error(
      `Iteration ${index}: ${transactionHash} -> HTTP ${res.status} ${String(res.body).substring(0, 200)}`
    );
  }

  sleep(1); // same pacing as the archived script
}
