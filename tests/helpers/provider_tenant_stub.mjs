export const tenantRuntime = { cogniInstance: null };

export function useCogniInstance() {
  return { cogniInstance: tenantRuntime.cogniInstance };
}
