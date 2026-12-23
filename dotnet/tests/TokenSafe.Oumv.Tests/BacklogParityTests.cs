using System.Net;
using System.Text.Json.Nodes;
using TokenSafe.Oumv;
using Xunit;

namespace TokenSafe.Oumv.Tests;

public sealed class BacklogParityTests
{
    [Fact]
    public void VerifyExpect_EvaluatesStatusFieldsAndPredicates()
    {
        var expect = JsonNode.Parse("""
            {"statusCode":[200,201],"fields":{"ok":true},"predicates":[{"path":"total","op":"gte","value":10}]}
            """)!.AsObject();
        var goodBody = JsonNode.Parse("""{"ok":true,"total":42}""");
        var (st, mm) = VerifyExpect.Evaluate(expect, 201, goodBody);
        Assert.Equal("passed", st);
        Assert.Empty(mm);

        var badBody = JsonNode.Parse("""{"ok":true,"total":2}""");
        var (st2, mm2) = VerifyExpect.Evaluate(expect, 200, badBody);
        Assert.Equal("failed", st2);
        Assert.Single(mm2);
    }

    [Fact]
    public void DbConstraints_ParsesSqlitePostgresAndSqlServerWithoutPii()
    {
        var sq = DbConstraints.ParseConstraintViolation(new Exception("UNIQUE constraint failed: users.email"));
        Assert.NotNull(sq);
        Assert.Equal("unique", sq!.Kind);
        Assert.Equal("users", sq.Table);
        Assert.Equal("email", sq.Column);

        var pg = DbConstraints.ParseConstraintViolation(new Exception("23505: duplicate key value violates unique constraint \"uq_orders_code\" on table \"orders\""));
        Assert.NotNull(pg);
        Assert.Equal("23505", pg!.SqlState);
        Assert.Equal("uq_orders_code", pg.Constraint);

        var ms = DbConstraints.ParseConstraintViolation(new Exception("Violation of UNIQUE KEY constraint 2627"));
        Assert.NotNull(ms);
        Assert.Equal("unique", ms!.Kind);
    }

    [Fact]
    public async Task OutboundSideEffectHandler_BlocksStubsAndPropagatesHeaders()
    {
        string? seenSession = null;
        string? seenTrace = null;
        var inner = new StubHandler(req =>
        {
            seenSession = req.Headers.TryGetValues("X-OUMV-Sandbox-Session", out var sv) ? sv.FirstOrDefault() : null;
            seenTrace = req.Headers.TryGetValues("traceparent", out var tv) ? tv.FirstOrDefault() : null;
            return new HttpResponseMessage(HttpStatusCode.OK);
        });
        var handler = new OumvOutboundSideEffectHandler(inner);
        using var client = new HttpClient(handler);

        var failScope = new SideEffectScope { Mode = "fail_closed", SandboxSession = "dn-1", Traceparent = "00-aa-bb-01" };
        using (OumvOutboundSideEffectHandler.Enter(failScope))
        {
            await Assert.ThrowsAsync<SideEffectBlockedException>(() => client.PostAsync("https://payments.example.com/charge", null));
            Assert.True(failScope.Blocked);
            Assert.Throws<SideEffectBlockedException>(() => OumvOutboundSideEffectHandler.GuardBrokerPublish("kafka", "orders.created"));
            var resp = await client.GetAsync("http://127.0.0.1:9999/health");
            Assert.Equal(HttpStatusCode.OK, resp.StatusCode);
        }
        Assert.Equal("dn-1", seenSession);
        Assert.Equal("00-aa-bb-01", seenTrace);

        var stubScope = new SideEffectScope { Mode = "record_stub" };
        using (OumvOutboundSideEffectHandler.Enter(stubScope))
        {
            var r = await client.PostAsync("https://mail.example.com/send", null);
            var text = await r.Content.ReadAsStringAsync();
            Assert.Contains("oumv_stub", text);
        }
    }

    private sealed class StubHandler(Func<HttpRequestMessage, HttpResponseMessage> fn) : HttpMessageHandler
    {
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken) =>
            Task.FromResult(fn(request));
    }
}
