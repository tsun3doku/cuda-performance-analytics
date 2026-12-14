SELECT
    k.id,
    k.short_name,
    k.demangled_name
FROM kernels k
JOIN applications a ON a.id = k.application_id
WHERE a.name = 'ParaMetal'
  AND k.short_name IN (
      'internalMomentumFluxKernel',
      'boundaryMomentumFluxKernel'
  )
ORDER BY k.short_name, k.id;
