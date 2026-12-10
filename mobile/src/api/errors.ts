export type ApiErrorKind = 'network' | 'timeout' | 'unauthorized' | 'server' | 'validation' | 'not_found' | 'conflict';

export class ApiError extends Error {
  readonly kind: ApiErrorKind;
  readonly status?: number;

  constructor(kind: ApiErrorKind, message: string, status?: number) {
    super(message);
    this.name = 'ApiError';
    this.kind = kind;
    this.status = status;
  }
}

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) {
    switch (error.kind) {
      case 'network':
        return 'Serveur injoignable. Vérifiez l’URL et votre connexion.';
      case 'timeout':
        return 'Le serveur met trop de temps à répondre.';
      case 'unauthorized':
        return 'Jeton refusé. Vérifiez le jeton d’accès.';
      case 'not_found':
        return 'Élément introuvable.';
      default:
        return error.message;
    }
  }
  return 'Une erreur inattendue est survenue.';
}
