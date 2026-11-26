# Requirements: OstschweizLive

_Revision 1 · updated 2026-11-26T21:01:28+00:00 · source: agent_

<!-- Edit freely, but keep the structure: section headings, '### ID: Title' lines and the '- **Field:** value' lines. To add a requirement use '### NEW: Title'. Every requirement needs at least one 'N. **Given** ... **When** ... **Then** ...' line. -->

## Summary

OstschweizLive is a docker-compose based, multi-service system that polls the Swiss public-transport open data API every 30 seconds for a configured set of stations around St. Gallen, normalizes departures and delays, and stores and fans them out to a browser single-page app. The ingest service must be resilient to API failures (backoff, jitter, circuit breaker) and must not lose the last known state when the upstream is down. The API service exposes read-only REST endpoints plus a WebSocket per station, and the frontend shows a live departure board, a delay chart and a 'data stale' indicator. Because the system is a public, read-only monitor with no accounts, the hard requirements are data correctness (timezones, null prognosis, cancellation, deduplication) and graceful degradation under upstream failure.

## Actors

- **Transit Rider**: Person using the web frontend to check live departures and delays for a station.
- **Frontend Client**: The single-page web application running in the rider's browser; it calls the REST API and subscribes to the station WebSocket.
- **Ingest Service**: Python service that polls the external stationboard API, normalizes departures, publishes to Redis and writes to Postgres.
- **API Service**: Python FastAPI service that serves REST endpoints and WebSocket streams from stored data.
- **Operator**: Developer or DevOps engineer who runs the docker-compose stack, configures the station list and runs the test suite.

## Functional Requirements

### REQ-001: Poll every configured station every 30 seconds

- **Priority:** must
- **Actors:** Ingest Service
- **Statement:** The system shall poll the external stationboard API once every 30 seconds for every configured station.
- **Rationale:** Regular polling is the only source of live departure data in the system.

**Acceptance criteria**

1. **Given** a mock stationboard API and 5 configured stations **When** the ingest service has been running for 60 seconds **Then** the mock API has received between 10 and 12 requests in total with at least 2 requests per station
2. **Given** a mock stationboard API and 5 configured stations **When** the ingest service has been running for 5 minutes **Then** the number of requests per station is between 9 and 13

### REQ-002: Request timeout of 10 seconds

- **Priority:** should
- **Actors:** Ingest Service
- **Statement:** The ingest service shall abort a stationboard HTTP request that has not completed within 10 seconds and count it as a failed attempt.
- **Rationale:** A hanging request would otherwise block the 30-second poll cycle.

**Acceptance criteria**

1. **Given** a mock API that accepts connections but never responds **When** the ingest service issues a request for station 'gss' **Then** the request is aborted after 10 s with a tolerance of 1 s and the failure is counted by the circuit breaker

### REQ-003: Normalize all timestamps to UTC

- **Priority:** must
- **Actors:** Ingest Service
- **Statement:** The system shall convert every timestamp received from the external API to UTC in ISO-8601 format with a 'Z' suffix before storing or publishing it.
- **Rationale:** Consistent UTC storage prevents off-by-one-hour errors between polling, storage and display.

**Acceptance criteria**

1. **Given** a raw departure with planned time '2025-03-04T08:15:00+0100' **When** it is normalized **Then** the stored planned_departure is '2025-03-04T07:15:00Z'
2. **Given** a raw departure with planned time '2025-10-26T02:30:00+0200', the first occurrence of the ambiguous autumn hour **When** it is normalized **Then** the stored planned_departure is '2025-10-26T00:30:00Z'
3. **Given** a raw departure with planned time '2025-10-26T02:30:00+0100', the second occurrence of the same local hour **When** it is normalized **Then** the stored planned_departure is '2025-10-26T01:30:00Z' and the two departures are distinct records
4. **Given** a raw departure with planned time '2025-03-04T00:05:00+0100' polled at '2025-03-03T23:55:00Z' **When** it is normalized **Then** the stored planned_departure is '2025-03-03T23:05:00Z' and the departure appears in the board

### REQ-004: Compute delay from the prognosis field

- **Priority:** must
- **Actors:** Ingest Service
- **Statement:** The system shall compute the delay of a departure in seconds as the difference between its prognosis departure time and its planned departure time, and shall store a null delay when the prognosis is absent.
- **Rationale:** The API reports real-time predictions only in the prognosis field, and a missing prognosis must not be misreported as a punctual train.

**Acceptance criteria**

1. **Given** a raw departure with planned '2025-03-04T08:15:00+0100' and prognosis '2025-03-04T08:18:00+0100' **When** it is normalized **Then** delay_seconds equals 180 and has_real_time is true
2. **Given** a raw departure with planned '2025-03-04T08:15:00+0100' and a null prognosis **When** it is normalized **Then** delay_seconds is null and has_real_time is false
3. **Given** one departure with a null delay and one with delay_seconds 300 in the last 24 hours **When** GET /stats/delays is called **Then** the average for that line is 300 and sample_count is 1

### REQ-005: Mark cancelled departures

- **Priority:** must
- **Actors:** Ingest Service
- **Statement:** The system shall mark a departure as cancelled when the external API reports it as cancelled, and shall exclude cancelled departures from delay statistics.
- **Rationale:** Cancelled trains have no meaningful delay and would distort the average.

**Acceptance criteria**

1. **Given** a stationboard response containing a cancelled departure **When** it is normalized **Then** the stored record has cancelled = true and appears in GET /stations/{id}/departures with cancelled = true
2. **Given** a stationboard with 4 cancelled departures of delay 600 s and 1 departure of delay 60 s **When** GET /stats/delays is called **Then** the average delay for that line is 60 s with sample_count = 1

### REQ-006: Deduplicate departures across polls

- **Priority:** must
- **Actors:** Ingest Service
- **Statement:** The system shall identify a departure by the tuple of station id, line, final destination and planned departure time in UTC, and shall update the existing record instead of creating a new one when the same departure is seen in a later poll.
- **Rationale:** Without a stable identity every 30-second poll would duplicate the whole board.

**Acceptance criteria**

1. **Given** the same departure appears in two consecutive polls with the same line, destination and planned time but a changed prognosis **When** the second poll is processed **Then** Postgres contains exactly one row for that departure and its delay_seconds reflects the second poll
2. **Given** two departures to the same destination that leave 10 minutes apart **When** both are ingested **Then** two distinct rows exist

### REQ-007: Persist the departure board in Postgres

- **Priority:** must
- **Actors:** Ingest Service
- **Statement:** The ingest service shall persist every normalized departure to Postgres so that the API service can serve the board without calling the external API.
- **Rationale:** Persisted data is what allows the system to keep serving when the external API is unavailable.

**Acceptance criteria**

1. **Given** a successful poll returning 12 departures for station 'gss' **When** the poll completes **Then** a count query on departures filtered by station_id 'gss' returns 12 rows
2. **Given** the external API is unreachable and the API service is started **When** GET /stations/gss/departures is called **Then** the 12 persisted departures are returned

### REQ-008: Publish changed departures to Redis Pub/Sub

- **Priority:** must
- **Actors:** Ingest Service
- **Statement:** The system shall publish every departure whose delay, prognosis or cancellation state changed to the Redis channel 'station:{station_id}' within 1 second of processing the poll.
- **Rationale:** Redis Pub/Sub is the decoupling mechanism between ingest and any number of WebSocket clients.

**Acceptance criteria**

1. **Given** a Redis subscriber on the channel 'station:gss' **When** a poll changes the delay of one departure from 0 to 180 s **Then** a JSON message containing the departure identity and delay_seconds = 180 is received within 1 second
2. **Given** a poll that returns exactly the same data as the previous poll **When** the poll is processed **Then** no message is published for 'station:gss'

### REQ-009: Exponential backoff with jitter on request failures

- **Priority:** must
- **Actors:** Ingest Service
- **Statement:** The system shall retry a failed stationboard request with exponential backoff starting at 1 second, doubling per attempt, capped at 60 seconds and with a random jitter of plus or minus 20 percent.
- **Rationale:** Backoff with jitter protects the external API and avoids synchronized retry storms.

**Acceptance criteria**

1. **Given** a mock API that returns HTTP 500 twice and then HTTP 200 **When** the ingest service polls that station **Then** the first three request timestamps are spaced by 1 s with a tolerance of 0.2 s and then by 2 s with a tolerance of 0.4 s
2. **Given** a mock API that returns HTTP 500 for 10 minutes **When** the ingest service keeps polling **Then** the interval between consecutive retries never exceeds 72 s

### REQ-010: Circuit breaker per station

- **Priority:** must
- **Actors:** Ingest Service
- **Statement:** The system shall open a circuit breaker for a station after 5 consecutive failed requests, shall stop polling that station for 60 seconds, and shall then send exactly one probe request before resuming normal polling.
- **Rationale:** A long outage must not consume the poll budget or hammer the upstream with requests.

**Acceptance criteria**

1. **Given** a mock API that returns HTTP 500 for station 'gss' **When** the circuit breaker is open **Then** no request for station 'gss' is sent for 60 s with a tolerance of 2 s, after which exactly one probe request is sent
2. **Given** the circuit breaker is open and the probe request returns HTTP 200 **When** the probe succeeds **Then** polling for station 'gss' resumes at the 30-second interval

### REQ-011: Isolate station failures from each other

- **Priority:** must
- **Actors:** Ingest Service
- **Statement:** The ingest service shall continue polling a station on its normal 30-second interval while another station is in backoff or circuit-open state.
- **Rationale:** The whole system must not degrade because one station's upstream data is broken.

**Acceptance criteria**

1. **Given** a mock API that returns HTTP 500 for station 'gss' and HTTP 200 for station 'wittenbach' **When** the ingest service has run for 3 minutes **Then** 'wittenbach' received between 5 and 7 requests while 'gss' received at most 8

### REQ-012: Serve the last known board when the upstream API is down

- **Priority:** must
- **Actors:** API Service, Transit Rider
- **Statement:** When the external API is unavailable, the API service shall keep returning the last successfully ingested departure board with a stale flag and the timestamp of the last successful poll instead of an empty board or an error.
- **Rationale:** Older departure data is still useful to riders, while a 5xx or an empty board is not.

**Acceptance criteria**

1. **Given** the last successful poll for station 'gss' was at 2025-03-04T10:00:00Z and the external API has returned HTTP 500 for 10 minutes **When** GET /stations/gss/departures is called **Then** the response is HTTP 200 with the last 12 departures, is_stale = true and last_success_at = '2025-03-04T10:00:00Z'
2. **Given** a station whose last successful poll is more than 90 seconds old **When** GET /stations/{id}/departures is called **Then** is_stale = true
3. **Given** a station whose last successful poll is 30 seconds old **When** GET /stations/{id}/departures is called **Then** is_stale = false

### REQ-013: List configured stations

- **Priority:** must
- **Actors:** API Service, Frontend Client
- **Statement:** The API service shall expose GET /stations returning all configured stations as a JSON array of objects with the fields id and name.
- **Rationale:** The frontend needs the station list to build the station picker.

**Acceptance criteria**

1. **Given** 5 stations are configured **When** GET /stations is called **Then** the response is HTTP 200 with a JSON array of 5 objects, each with a non-empty id and name
2. **Given** no station is configured **When** GET /stations is called **Then** the response is HTTP 200 with an empty JSON array

### REQ-014: Return the upcoming departure board for a station

- **Priority:** must
- **Actors:** API Service, Frontend Client
- **Statement:** The API service shall expose GET /stations/{id}/departures returning the 30 soonest upcoming departures of the station sorted ascending by planned departure time, each with the fields departure_id, line, destination, planned_departure, expected_departure, delay_seconds, has_real_time, cancelled, last_success_at and is_stale.
- **Rationale:** This is the primary read endpoint that the departure board and the delay chart rely on.

**Acceptance criteria**

1. **Given** a stored board with 10 departures in the past and 35 in the future **When** GET /stations/gss/departures is called **Then** the response contains exactly 30 items, all with planned_departure in the future, sorted ascending
2. **Given** a stored departure with a null delay **When** GET /stations/gss/departures is called **Then** the item contains the field delay_seconds with value null and has_real_time with value false

### REQ-015: Reject unknown station ids

- **Priority:** must
- **Actors:** API Service, Frontend Client
- **Statement:** The API service shall answer GET /stations/{id}/departures with HTTP 404 and a JSON body containing an error message when the station id is not configured.
- **Rationale:** Silent empty boards hide configuration errors and break the frontend.

**Acceptance criteria**

1. **Given** no station with id 'unknown' is configured **When** GET /stations/unknown/departures is called **Then** the response is HTTP 404 and the body contains a non-empty error field

### REQ-016: Delay statistics per line and hour

- **Priority:** must
- **Actors:** API Service, Frontend Client
- **Statement:** The API service shall expose GET /stats/delays returning, for each line and each hour of the last 24 hours, the average delay in seconds and the number of samples, excluding cancelled departures and departures without a delay value.
- **Rationale:** The delay chart is the only aggregate view of punctuality and needs a fixed, documented shape.

**Acceptance criteria**

1. **Given** 3 departures of line 'S1' between 09:00 and 09:59 UTC with delays 60 s, 120 s and 300 s **When** GET /stats/delays is called **Then** the array contains an entry with line 'S1', hour_start '2025-03-04T09:00:00Z', avg_delay_seconds 160 and sample_count 3
2. **Given** a departure older than 24 hours **When** GET /stats/delays is called **Then** that departure does not contribute to any entry

### REQ-017: WebSocket sends a snapshot on connect

- **Priority:** must
- **Actors:** API Service, Frontend Client
- **Statement:** The API service shall send the current departure board of the station to a client that connects to /ws/stations/{id} as the first message.
- **Rationale:** A client that connects must be able to render the board without an additional REST call.

**Acceptance criteria**

1. **Given** a station with 12 stored departures **When** a WebSocket client connects to /ws/stations/gss **Then** the first message received within 2 seconds is a JSON object with type 'snapshot' containing 12 departures

### REQ-018: WebSocket pushes live updates

- **Priority:** must
- **Actors:** API Service, Frontend Client
- **Statement:** The API service shall push every Redis update of a station to all WebSocket clients connected to that station as a JSON message.
- **Rationale:** Live updates without polling are the core value of the departure board.

**Acceptance criteria**

1. **Given** one WebSocket client connected to /ws/stations/gss **When** a message is published on the Redis channel 'station:gss' **Then** the client receives a JSON message of type 'update' within 2 seconds containing the same departure_id

### REQ-019: Reject WebSocket connections for unknown stations

- **Priority:** should
- **Actors:** API Service, Frontend Client
- **Statement:** The API service shall close a WebSocket connection to /ws/stations/{id} with close code 4404 when the station id is not configured.
- **Rationale:** The client must be able to distinguish a wrong station id from a network failure.

**Acceptance criteria**

1. **Given** no station with id 'unknown' is configured **When** a client connects to /ws/stations/unknown **Then** the connection is closed with code 4404 within 2 seconds

### REQ-020: Clean up WebSocket subscriptions on disconnect

- **Priority:** must
- **Actors:** API Service
- **Statement:** The API service shall remove a disconnected client's subscription within 5 seconds and shall unsubscribe from the Redis channel of a station when the last client of that station disconnects.
- **Rationale:** Leaked subscriptions cause memory growth and wasted Redis fan-out at 1000 clients.

**Acceptance criteria**

1. **Given** 10 clients connected to /ws/stations/gss **When** all 10 close their connections **Then** within 5 seconds the Redis subscription count for 'station:gss' is 0
2. **Given** 200 clients connect and disconnect in a loop 5 times **When** the loop ends and all clients are disconnected **Then** the API process open connection count returns to the baseline and the Redis subscription count for that station is 0

### REQ-021: Station picker

- **Priority:** must
- **Actors:** Frontend Client, Transit Rider
- **Statement:** The frontend shall show a station picker populated from GET /stations that lets the rider select exactly one station whose board is displayed.
- **Rationale:** Every other view is scoped to one station, so the picker is the entry point of the app.

**Acceptance criteria**

1. **Given** the stations gss, stfiden, wittenbach, gossau and rorschach are configured **When** the rider opens the frontend **Then** the picker lists exactly these 5 station names and 'St. Gallen' is preselected
2. **Given** the picker is open and station 'Gossau SG' is selected **When** the selection is confirmed **Then** the board request for 'gossau' is issued and the board header shows 'Gossau SG'

### REQ-022: Live departure board

- **Priority:** must
- **Actors:** Frontend Client, Transit Rider
- **Statement:** The frontend shall display the departure board of the selected station and update it in place whenever a WebSocket message arrives, without a page reload.
- **Rationale:** The board is the main output of the system and must stay current without user interaction.

**Acceptance criteria**

1. **Given** the board of station 'gss' shows line 'S1' with delay 0 s **When** an update message for that departure with delay 180 s arrives **Then** the row for line 'S1' shows 180 s or +3 min within 2 seconds and the page was not reloaded
2. **Given** the board is displayed **When** a WebSocket update arrives that adds a departure at the top of the list **Then** the list re-renders sorted by planned departure time ascending

### REQ-023: Stale data indicator

- **Priority:** must
- **Actors:** Frontend Client, Transit Rider
- **Statement:** The frontend shall show a visible data-stale indicator while no WebSocket update has been received for the selected station for more than 90 seconds, and shall hide it again after the next message arrives.
- **Rationale:** Riders must not mistake a frozen board for live data.

**Acceptance criteria**

1. **Given** the last message for station 'gss' was received 91 seconds ago **When** the frontend re-renders **Then** an element with the text 'data stale' is visible
2. **Given** the data-stale indicator is visible **When** a WebSocket update message arrives **Then** the indicator is hidden within 1 second

### REQ-024: Delay chart from the statistics endpoint

- **Priority:** should
- **Actors:** Frontend Client, Transit Rider
- **Statement:** The frontend shall render a chart of the average delay per hour for the last 24 hours from GET /stats/delays for the selected station.
- **Rationale:** The chart turns the stored data into an at-a-glance punctuality picture.

**Acceptance criteria**

1. **Given** GET /stats/delays returns 24 hourly entries **When** the frontend is loaded **Then** the chart renders 24 bars with the values 160, 0 and 300 taken from the response
2. **Given** GET /stats/delays returns an empty array **When** the frontend is loaded **Then** the chart area shows the text 'No delay data yet' and no bar

### REQ-025: Automatic WebSocket reconnection

- **Priority:** should
- **Actors:** Frontend Client
- **Statement:** The frontend shall reconnect a dropped WebSocket with exponential backoff between 1 and 30 seconds and shall show the data-stale indicator until the connection is re-established.
- **Rationale:** Mobile networks and laptop sleep make dropped connections the normal case.

**Acceptance criteria**

1. **Given** the WebSocket is open and the API service is stopped **When** the connection closes **Then** the frontend shows 'data stale' and retries after 1 s, 2 s, 4 s, 8 s, 16 s and 30 s
2. **Given** the frontend is in reconnect mode **When** the API service is started again **Then** the WebSocket reconnects and the board renders again within 35 seconds

### REQ-026: One-command stack startup

- **Priority:** must
- **Actors:** Operator
- **Statement:** The system shall start all services (postgres, redis, ingest-service, api-service, frontend) with a single docker compose up command on a clean machine.
- **Rationale:** The whole delivery is judged on the stack starting reproducibly.

**Acceptance criteria**

1. **Given** a clean checkout and no running containers **When** docker compose up -d is executed **Then** all containers reach the running state and docker compose ps shows started or healthy state within 90 seconds
2. **Given** the stack is running **When** GET http://localhost:8000/stations is called **Then** the response is HTTP 200 with the configured stations

### REQ-027: Configurable station list

- **Priority:** must
- **Actors:** Operator, Ingest Service, API Service
- **Statement:** The system shall read the station list (station id, display name, upstream station id) from a configuration file that is mounted into the containers, so that changing the list requires no code change.
- **Rationale:** Stations are operational data, not code, and must be changeable without a rebuild.

**Acceptance criteria**

1. **Given** the station config contains 5 stations **When** the stack is started **Then** GET /stations returns 5 stations and the ingest service polls 5 stations
2. **Given** 'Gossau SG' is added to the config file and the stack is restarted **When** the stack is up again **Then** GET /stations returns 6 stations and the ingest service polls 6 stations

### REQ-028: Design decisions documented

- **Priority:** must
- **Actors:** Operator
- **Statement:** The delivered system shall document and justify in DESIGN.md the deduplication identity, the behavior during an upstream outage of 10 minutes, the data retention and aggregation strategy, and the WebSocket fan-out strategy for 1000 clients on one station.
- **Rationale:** These four decisions shape the architecture and must be reviewable, not implicit.

**Acceptance criteria**

1. **Given** the repository **When** DESIGN.md is read **Then** it contains one section for each of the four topics, each with a written justification containing at least one explicit trade-off

### REQ-029: Unit tests for normalization

- **Priority:** must
- **Actors:** Operator
- **Statement:** The delivered system shall provide unit tests covering the normalization of null prognoses, cancelled departures, midnight rollover and DST transitions.
- **Rationale:** Normalization is where the subtle data errors such as timezones and missing prognosis arise.

**Acceptance criteria**

1. **Given** the repository **When** the unit test command is executed offline **Then** all tests pass and the run contains at least one test per case: null prognosis, cancelled, midnight rollover, DST spring-forward and DST fall-back

### REQ-030: Integration test with recorded fixtures

- **Priority:** must
- **Actors:** Operator
- **Statement:** The delivered system shall provide an integration test that runs the ingest service against recorded real stationboard responses served by a mocked HTTP server.
- **Rationale:** Recorded real responses keep the test realistic while remaining deterministic.

**Acceptance criteria**

1. **Given** the fixture file 'stgallen_2025-03-04.json' and a mock server **When** the integration test command is executed **Then** the test asserts the expected number of normalized departures in Postgres and the expected Redis message for at least one changed departure

### REQ-031: End-to-end test over WebSocket

- **Priority:** must
- **Actors:** Operator
- **Statement:** The delivered system shall provide an end-to-end test that starts the docker-compose stack, connects a WebSocket client to a station and asserts that at least one update message arrives.
- **Rationale:** Only an E2E test proves that ingest, Redis, API and WebSocket actually work together.

**Acceptance criteria**

1. **Given** the compose stack with a mocked external API **When** the E2E test connects to /ws/stations/gss and waits **Then** a message of type 'snapshot' and at least one message of type 'update' arrive within 60 seconds and the test exits with code 0

### REQ-032: Chaos test for upstream failures

- **Priority:** should
- **Actors:** Operator
- **Statement:** The delivered system shall provide a chaos test in which the mocked external API returns HTTP 500 and timeouts, verifying that the backoff and circuit breaker engage and that the frontend shows the stale indicator instead of an error.
- **Rationale:** The degradation path is the most likely failure in production and must be tested, not assumed.

**Acceptance criteria**

1. **Given** a mock API that returns HTTP 500 for 10 minutes **When** the chaos test runs **Then** the test asserts increasing retry intervals, an open circuit breaker, GET /stations/gss/departures still returning HTTP 200 with is_stale = true, and the 'data stale' indicator visible in a headless browser
2. **Given** the mock API recovers after the outage **When** the next poll succeeds **Then** is_stale becomes false and the 'data stale' indicator disappears within 60 seconds

### REQ-033: Health endpoints

- **Priority:** should
- **Actors:** Operator, API Service, Ingest Service
- **Statement:** The API service and the ingest service shall expose a health endpoint that reports the reachability of their Postgres and Redis dependencies.
- **Rationale:** docker-compose health checks and operators need an unambiguous liveness signal.

**Acceptance criteria**

1. **Given** the stack is running and Postgres and Redis are reachable **When** GET /health is called on the API service **Then** the response is HTTP 200 and the JSON body reports the status ok for both dependencies
2. **Given** Redis is stopped **When** GET /health is called on the API service **Then** the response is HTTP 503 and the JSON body reports the redis dependency as down

## Non-Functional Requirements

### NFR-001: WebSocket fan-out for 1000 clients per station

- **Category:** performance
- **Statement:** With 1000 concurrent WebSocket clients subscribed to the same station, the API service shall deliver each update message to 95 percent of connected clients within 2 seconds while holding at most one Redis subscription per station.

**Acceptance criteria**

1. **Given** 1000 WebSocket clients connected to /ws/stations/gss **When** one update is published on the Redis channel 'station:gss' **Then** the 95th percentile delivery time is at most 2 seconds and the Redis PUBSUB NUMSUB count for 'station:gss' is exactly 1

### NFR-002: Departure endpoint latency

- **Category:** performance
- **Statement:** The API service shall answer GET /stations/{id}/departures with a 95th percentile server-side latency of at most 300 ms and a maximum of 1000 ms when 50000 departure rows are stored.

**Acceptance criteria**

1. **Given** 50000 departure rows in Postgres **When** 200 sequential requests to GET /stations/gss/departures are measured **Then** the p95 latency is at most 300 ms and no single response exceeds 1000 ms

### NFR-003: End-to-end data freshness

- **Category:** performance
- **Statement:** The system shall make a change of a departure's delay visible on the frontend within 35 seconds of the change appearing in the external API, assuming a 30-second poll interval.

**Acceptance criteria**

1. **Given** a running stack with a mocked external API **When** a delay change is injected into the mock at time T **Then** the WebSocket client receives the corresponding update message no later than T plus 35 seconds

### NFR-004: Read availability during upstream outage

- **Category:** availability
- **Statement:** The system shall keep returning HTTP 200 on all REST endpoints for 100 percent of requests during an external API outage of up to 60 minutes.

**Acceptance criteria**

1. **Given** the external API returns HTTP 500 for 10 minutes **When** 500 requests to the endpoints /stations and /stations/gss/departures are issued **Then** all 500 responses have status 200 and the board content equals the last successfully ingested board

### NFR-005: Stability under continuous upstream failure

- **Category:** reliability
- **Statement:** The ingest service shall survive 100 consecutive failed stationboard requests without crashing, and its resident memory shall grow by less than 50 MB over one hour of continuous failures.

**Acceptance criteria**

1. **Given** a mock API that returns HTTP 500 for every request **When** the ingest service runs for 60 minutes **Then** the container is still running, the restart count is 0 and the RSS growth is less than 50 MB

### NFR-006: Offline, fast test suite

- **Category:** maintainability
- **Statement:** The complete automated test suite covering unit, integration, E2E and chaos tests shall run without internet access and finish within 5 minutes on a machine with 4 vCPUs.

**Acceptance criteria**

1. **Given** a machine with network access disabled and 4 vCPUs **When** the documented test command is executed **Then** the suite exits with code 0 within 300 seconds

### NFR-007: Reproducible startup on a small machine

- **Category:** portability
- **Statement:** The whole stack shall start on a machine with 2 vCPUs and 4 GB RAM and reach a healthy state within 90 seconds.

**Acceptance criteria**

1. **Given** a host with 2 vCPUs and 4 GB RAM and no cached images **When** docker compose up is executed **Then** all five services report healthy within 90 seconds

### NFR-008: No personal data and no authentication

- **Category:** compliance
- **Statement:** The system shall not require authentication and shall not persist any end-user data: no user accounts, no cookies, and no client IP addresses or identifiers in Postgres.

**Acceptance criteria**

1. **Given** the running stack **When** the Postgres schema is inspected **Then** no table contains a column for user id, cookie, session or client IP address and all REST endpoints are reachable without credentials

### NFR-009: Bounded data retention

- **Category:** other
- **Statement:** The system shall delete individual departure records older than 7 days and hourly delay aggregates older than 90 days, keeping the Postgres data volume below 1 GB after 30 days of continuous operation.

**Acceptance criteria**

1. **Given** departure records that are 8 days old **When** the retention job runs **Then** those records are deleted and no record older than 7 days remains
2. **Given** the stack has been running for 30 days **When** the Postgres database size is queried **Then** the result is below 1 GB

## Assumptions

- All endpoints are public and read-only; there is no login, user account or role model in the system. _(source: inferred; related: REQ-013, REQ-014, REQ-016, NFR-008)_
- The station list is maintained in a configuration file (id, display name, upstream station id) outside the code; the five stations named in the description are the default content. _(source: inferred; related: REQ-001, REQ-027, REQ-013)_
- The external transport.opendata.ch API requires no authentication and no API key. _(source: inferred; related: REQ-001, REQ-002)_
- Individual departure records are retained for 7 days and hourly delay aggregates for 90 days; both values are configurable and the exact strategy is to be justified in DESIGN.md. _(source: inferred; related: NFR-009, REQ-016, REQ-028)_
- During an upstream outage the system serves the last known board marked as stale rather than an empty board; the staleness threshold is 90 seconds in both the API and the frontend. _(source: inferred; related: REQ-012, REQ-023, REQ-032, NFR-004)_
- The frontend is implemented as a plain HTML/CSS/JavaScript single-page app without a build step; the choice and its justification are recorded in DESIGN.md. _(source: inferred; related: REQ-021, REQ-022, REQ-028)_
- The departure board shows the next 30 upcoming departures of the selected station. _(source: inferred; related: REQ-014)_
- The delay chart is driven by GET /stats/delays over the last 24 hours and can be filtered by the selected station. _(source: inferred; related: REQ-016, REQ-024)_
- The system is deployed as a single node with one api-service replica; horizontal scaling across replicas is not part of the delivery. _(source: inferred; related: NFR-001, REQ-026)_
- The user interface is English-only and station names are shown exactly as returned by the API. _(source: inferred; related: REQ-021, REQ-022)_
- The ingest service keeps the state used for deduplication in Postgres, so it survives container restarts. _(source: inferred; related: REQ-006, REQ-007)_

## Out of Scope

- User accounts, login, personalisation and saved favourite stations.
- Ticket purchase, fare information and booking.
- Journey planning, routing and connection or transfer suggestions.
- Push notifications, email or SMS alerts for delays.
- Additional departure sources (SBB, buses, trams) beyond the configured stationboard API.
- Multi-language user interface and translated station names.
- Horizontal scaling of the API service across multiple replicas or a Redis cluster.
- Long-term analytics, data export and reporting beyond the 90-day aggregation.
- Native mobile applications.
- Real-time vehicle positions and track or platform change predictions beyond the API fields.
