package se.laz.casual.example.json;

import com.google.gson.JsonElement;
import io.quarkus.runtime.annotations.RegisterForReflection;

import java.util.List;

@RegisterForReflection
public record CasualJsonRequest(List<JsonElement> params)
{
    public CasualJsonRequest
    {
        params = params == null ? List.of() : List.copyOf(params);
    }
}
