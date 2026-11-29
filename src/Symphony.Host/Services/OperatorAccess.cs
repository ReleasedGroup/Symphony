using System.Net;

namespace Symphony.Host.Services;

internal static class OperatorAccess
{
    internal static async ValueTask<object?> Filter(EndpointFilterInvocationContext context, EndpointFilterDelegate next)
    {
        var request = context.HttpContext.Request;
        context.HttpContext.Response.Headers.CacheControl = "no-store";
        var gateway = context.HttpContext.RequestServices.GetService<MarketplaceGateway>();
        bool read = HttpMethods.IsGet(request.Method);
        var allowed = gateway is null ? LocalRequest(request) :
            read ? gateway.Authorized(request) : gateway.AuthorizedWrite(request);
        return allowed ? await next(context) : Results.Json(new { error = new
        {
            code = "operator_access_required",
            message = "Open the dashboard through the operator gateway or on the host’s loopback address."
        } }, statusCode: StatusCodes.Status403Forbidden);
    }

    private static bool LocalRequest(HttpRequest request)
    {
        var peer = request.HttpContext.Connection.RemoteIpAddress;
        var host = request.Host.Host.Trim('[', ']');
        bool localHost = host.Equals("localhost", StringComparison.OrdinalIgnoreCase) ||
            (IPAddress.TryParse(host, out var address) && IPAddress.IsLoopback(address));
        if (peer is null || !IPAddress.IsLoopback(peer.IsIPv4MappedToIPv6 ? peer.MapToIPv4() : peer) || !localHost)
            return false;
        var origin = request.Headers.Origin;
        return origin.Count == 0 || string.Equals(origin.ToString(), $"{request.Scheme}://{request.Host}", StringComparison.OrdinalIgnoreCase);
    }
}
