/**
 * The paths this surface links to, named once.
 *
 * `REVIEW_QUEUE_PATH` is the Brain review queue the assistant's route map also
 * calls `review_queue`; accepted material from a connected source arrives there
 * as a proposal, never as knowledge.
 *
 * `DREAMING_REPORT_PATH` opens the existing overnight report inside the Company
 * Brain surface (`BrainDreamingSection`, anchored by its heading) rather than a
 * second copy of that report.
 */
export const SOURCES_PATH = '/sources';
export const REVIEW_QUEUE_PATH = '/knowledge?view=brain';
export const DREAMING_REPORT_PATH = '/knowledge?view=brain#brain-dreaming-title';
