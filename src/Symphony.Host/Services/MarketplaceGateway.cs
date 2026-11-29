using System.Security.Cryptography;
using System.Text;

namespace Symphony.Host.Services;

internal sealed class MarketplaceGateway(string origin, string proofHash)
{
    private readonly byte[] expectedHash = Convert.FromHexString(proofHash);

    internal bool Authorized(HttpRequest request)
    {
        var proof = request.Headers["X-Symphony-Options-Proof"].ToString();
        return proof.Length == 64 && CryptographicOperations.FixedTimeEquals(
            SHA256.HashData(Encoding.ASCII.GetBytes(proof)), expectedHash);
    }

    internal bool AuthorizedWrite(HttpRequest request) =>
        request.Headers.Origin.ToString() == origin && Authorized(request);
}
