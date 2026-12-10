export type JobStatus = 'new' | 'reviewed' | 'applied' | 'interview' | 'offer' | 'rejected' | 'archived';
export type Recommendation = 'strong_match' | 'possible_match' | 'weak_match' | 'insufficient_information';
export type EligibilityStatus = 'eligible' | 'ineligible' | 'unknown';

export interface Job {
  id: string;
  title: string;
  company: string;
  location: string | null;
  description: string | null;
  source: string;
  external_id: string | null;
  source_url: string | null;
  employment_type: string | null;
  salary: string | null;
  score: number | null;
  score_reason: string | null;
  published_at: string | null;
  scoring_provider: string | null;
  scored_at: string | null;
  status: JobStatus;
  is_favorite: boolean;
  created_at: string;
  updated_at: string;
}

export interface JobUpdate {
  status?: JobStatus;
  is_favorite?: boolean;
}

export interface JobListParams {
  status?: JobStatus;
  is_favorite?: boolean;
  skip?: number;
  limit?: number;
}

export interface EligibilityResult {
  status: EligibilityStatus;
  work_mode: string;
  reasons: string[];
  to_verify: string[];
  evidence: string[];
}

export interface Scoring {
  job_id: string;
  scored: boolean;
  score: number | null;
  technical_score: number | null;
  confidence: number | null;
  recommendation: Recommendation | null;
  eligibility_status: EligibilityStatus | null;
  eligibility: EligibilityResult | null;
  warnings: string[];
  summary: string | null;
  matching_skills: string[];
  missing_skills: string[];
  strengths: string[];
  concerns: string[];
  scoring_provider: string | null;
  scored_at: string | null;
  is_stale: boolean;
  stale_reasons: string[];
  manual_score: boolean;
}

export type ScoringOutcome = 'scored' | 'unchanged' | 'skipped_manual_score' | 'not_found' | 'deferred' | 'failed';

export interface ScoringJobResponse {
  item: {
    job_id: string;
    outcome: ScoringOutcome;
    score: number | null;
    recommendation: Recommendation | null;
    provider: string | null;
    ai_error: string | null;
    error: string | null;
  };
  scoring: Scoring | null;
}

export interface ScoringStats {
  total_jobs: number;
  scored: number;
  unscored: number;
  insufficient_information: number;
  manual_scores: number;
  stale: number;
  average_score: number | null;
  by_recommendation: Record<string, number>;
  last_scored_at: string | null;
}
